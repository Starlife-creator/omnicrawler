"""A delivered built-in cursor task can become a method, never an authorization."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from omnicrawler.cli import main
from omnicrawler.commands.template import execute
from omnicrawler.core.config import load_config
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.templates.formal_capture import _project


@pytest.fixture
def api(tmp_path, monkeypatch):
    hits = []

    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            request = urlsplit(self.path)
            if request.path == "/robots.txt":
                body, kind = b"User-agent: *\nAllow: /\n", "text/plain"
            elif request.path == "/items":
                query = parse_qs(request.query)
                term = query.get("q", [""])[0]
                cursor = query.get("cursor", [""])[0]
                hits.append((term, cursor))
                item = {"id": 2 if cursor == "last-page" else 1, "title": term}
                page = {"items": [item], "next": None if cursor else "last-page"}
                if term == "missing-end" and cursor:
                    del page["next"]
                body = json.dumps(page).encode()
                kind = "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            if "uses-session" in request.query:
                self.send_header("Set-Cookie", "session=synthetic; Path=/")
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    monkeypatch.chdir(tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/items"
        raw = {
            "project": {"name": "sender-private-name", "root": ".", "workspace": str(tmp_path / "sender-work")},
            "source": {"kind": "rest", "seeds": [url], "params": {"q": "private-term"},
                       "pagination": {"type": "cursor", "next_path": "$.next", "parameter": "cursor"}},
            "crawl": {"same_host": True, "allow_domains": ["127.0.0.1"], "concurrency": 1,
                      "max_pages": 5, "max_depth": 3},
            "http": {"respect_robots": True, "auto_browser_fallback": False,
                     "allow_private_network": True, "delay_seconds": 0},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [server.server_port]},
            "extract": {"mode": "json", "item_path": "$.items[*]",
                        "fields": {"id": {"path": "id"}, "title": {"path": "title"}}},
            "outputs": {"jsonl": True, "csv": True, "xlsx": False},
        }
        task = tmp_path / "sender.yaml"
        task.write_text(yaml.safe_dump(raw), encoding="utf-8")
        yield task, url, hits
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _items(result):
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", 2, 0)
    rows = Path(result["export"]["files"]["jsonl"]).read_text(encoding="utf-8").splitlines()
    return [(item["id"], item["title"]) for item in (json.loads(line)["data"] for line in rows)]


def _snapshot(workspace):
    return {p.relative_to(workspace): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in workspace.rglob("*") if p.is_file()}


def test_formal_capture_rebind_and_fresh_trial(api, tmp_path):
    task, url, hits = api
    first = ApplicationService(task).run()
    assert _items(first) == [(1, "private-term"), (2, "private-term")]
    assert hits == [("private-term", ""), ("private-term", "last-page")]
    original = _snapshot(tmp_path / "sender-work")
    method = tmp_path / "templates" / "cursor.yaml"
    main(["templates", "capture", "user/cursor", "-c", str(task), "--run-id", first["run_id"], "-o", str(method)])
    payload = method.read_text(encoding="utf-8")
    for value in ("127.0.0.1", "sender-private-name", "private-term", "sender-work", "last-page",
                  "allow_private_network: true", "webhook", "cookies", "credentials", "auth:", "headers:"):
        assert value not in payload
    reference = yaml.safe_load(payload)["template"]["acceptance_reference"]
    assert reference["historical_reference_only"] is True
    assert reference["plan_hash"] == first["plan_hash"]
    target = tmp_path / "receiver.yaml"
    render = ["templates", "render", "user/cursor", "-o", str(target)]
    with pytest.raises(SystemExit):
        main([*render, "--set", f"seed_url_1={url}"])
    assert not target.exists()
    main([*render, "--set", f"seed_url_1={url}", "--set", "approved_domain=127.0.0.1",
          "--set", "param_q=rebound"])
    rebound = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert not rebound["http"].get("allow_private_network")
    assert rebound["egress"]["allowed_domains"] == ["127.0.0.1"]
    # New local authorization is a receiver action, not included in the method.
    rebound["project"]["workspace"] = str(tmp_path / "receiver-work")
    rebound["http"].update(allow_private_network=True, delay_seconds=0)
    target.write_text(yaml.safe_dump(rebound), encoding="utf-8")
    receiver = ApplicationService(target)
    with pytest.raises(ValueError, match="试跑"):
        receiver.run(require_sample_match=True)
    assert len(hits) == 2
    sample = receiver.sample(pages=2)
    assert sample["ok"] is True
    approved = target.read_bytes()
    target.write_bytes(approved.replace(b"rebound", b"not-approved"))
    with pytest.raises(ValueError, match="试跑"):
        ApplicationService(target).run(require_sample_match=True)
    target.write_bytes(approved)
    second = receiver.run(require_sample_match=True)
    assert second["execution"]["bound_to_trial"] is True
    assert _items(second) == [(1, "rebound"), (2, "rebound")]
    assert hits[2:] == [("rebound", ""), ("rebound", "last-page")] * 2
    assert _snapshot(tmp_path / "sender-work") == original


def _capture(task, run_id, method, **kwargs):
    return execute("capture", template_id="user/cursor", config=str(task), output=str(method), run_id=run_id, **kwargs)


def test_only_one_proof_and_no_overwrite_or_custom_parameter_paths(api, tmp_path):
    task, _, hits = api
    method = tmp_path / "templates" / "closed.yaml"
    args = ["templates", "capture", "user/cursor", "-c", str(task), "-o", str(method)]
    for flags in ([], ["--run-id", "a" * 32, "--acceptance", "manual.json"]):
        with pytest.raises(SystemExit) as exc:
            main([*args, *flags])
        assert exc.value.code == 2
    for options in ({"acceptance": "manual.json"}, {"force": True}, {"parameter_file": "slots.json"}):
        with pytest.raises(ValueError):
            _capture(task, "a" * 32, method, **options)
    with pytest.raises(ValueError):
        _capture(task, "a" * 32, method)
    assert not method.parent.exists() and not (tmp_path / "sender-work").exists() and not hits


def test_formal_capture_checks_rebinding_before_new_file_or_request(api, tmp_path):
    task, url, hits = api
    run = ApplicationService(task).run()
    method = tmp_path / "templates" / "cursor.yaml"
    answer = _capture(task, run["run_id"], method)
    assert answer["historical_reference_only"] is True and "不构成访问授权" in answer["next"]
    assert set(answer["bindings"]) == {"seed_url_1", "approved_domain", "param_q"}
    target = tmp_path / "receiver.yaml"
    other_port = 13579 if urlsplit(url).port != 13579 else 13580
    for seed, domain in (
        (url.replace("http:", "https:"), "127.0.0.1"),
        (f"http://127.0.0.1:{other_port}/items", "127.0.0.1"),
        (url + "/different", "127.0.0.1"),
        (url + "?q=embedded", "127.0.0.1"),
        (url, "*"), (url, "localhost"),
    ):
        with pytest.raises(ValueError):
            execute("render", template_id="user/cursor", output=str(target),
                    sets=[f"seed_url_1={seed}", f"approved_domain={domain}", "param_q=new"])
        assert not target.exists()
    original = task.read_bytes()
    with pytest.raises(ValueError):
        execute("render", template_id="user/cursor", output=str(task), force=True,
                sets=[f"seed_url_1={url}", "approved_domain=127.0.0.1", "param_q=new"])
    assert task.read_bytes() == original and len(hits) == 2


def test_default_xlsx_delivery_and_modified_method_are_checked(api, tmp_path):
    task, url, hits = api
    original = yaml.safe_load(task.read_text(encoding="utf-8"))
    original.pop("outputs")
    task.write_text(yaml.safe_dump(original), encoding="utf-8")
    run = ApplicationService(task).run()
    method = tmp_path / "templates" / "cursor.yaml"
    _capture(task, run["run_id"], method)
    saved = yaml.safe_load(method.read_text(encoding="utf-8"))
    assert saved["outputs"]["xlsx"] is True and Path(run["export"]["files"]["xlsx"]).is_file()
    saved["updates"] = {"notifications": {"enabled": False, "webhook_token_ref": "synthetic-only"}}
    method.write_text(yaml.safe_dump(saved), encoding="utf-8")
    target = tmp_path / "rebound.yaml"
    with pytest.raises(ValueError, match="方法内容已变更"):
        execute("render", template_id="user/cursor", output=str(target),
                sets=[f"seed_url_1={url}", "approved_domain=127.0.0.1", "param_q=new"])
    assert len(hits) == 2 and not target.exists()


def test_dynamic_reference_rejected_before_secret_resolution(api, tmp_path, monkeypatch):
    task, _, hits = api

    def unexpected(*_args):
        pytest.fail("formal capture must never resolve secrets")

    monkeypatch.setattr("omnicrawler.core.credentials.get_secret", unexpected)
    original = task.read_bytes()
    for ref in (b"secret://synthetic-only", b"$" + b"{SYNTHETIC_NOT_A_KEY}"):
        task.write_bytes(original.replace(b"private-term", ref))
        with pytest.raises(ValueError, match="密钥或环境变量"):
            _capture(task, "a" * 32, tmp_path / "method.yaml")
    assert not hits and not (tmp_path / "method.yaml").exists()


def test_replaced_export_changed_config_or_other_task_cannot_claim_a_run(api, tmp_path):
    task, _, hits = api
    run = ApplicationService(task).run()
    method = tmp_path / "templates" / "cursor.yaml"
    original = task.read_bytes()
    other = tmp_path / "other.yaml"
    other.write_bytes(original)
    with pytest.raises(ValueError):
        _capture(other, run["run_id"], method)
    with pytest.raises(ValueError):
        _capture(task, "f" * 32, method)
    with pytest.raises(ValueError):
        _capture(task, run["run_id"], task)
    assert task.read_bytes() == original
    with pytest.raises(ValueError):
        _capture(task, run["run_id"], tmp_path / "sender-work" / "method.yaml")
    task.write_bytes(original.replace(b"private-term", b"other-term"))
    with pytest.raises(ValueError, match="计划"):
        _capture(task, run["run_id"], method)
    task.write_bytes(original)
    records = Path(run["export"]["files"]["jsonl"])
    records.write_bytes(records.read_bytes().replace(b"private-term", b"changed-term"))
    before = _snapshot(tmp_path / "sender-work")
    with pytest.raises(ValueError, match="交付"):
        _capture(task, run["run_id"], method)
    assert _snapshot(tmp_path / "sender-work") == before and not method.parent.exists() and len(hits) == 2


@pytest.mark.parametrize(("term", "limit"), [
    ("private-term", 1), ("private-term", 3), ("missing-end", None), ("uses-session", None),
])
def test_reject_budget_override_missing_cursor_or_cookie_dependent_delivery(api, tmp_path, term, limit):
    task, _, hits = api
    task.write_bytes(task.read_bytes().replace(b"private-term", term.encode()))
    run = ApplicationService(task).run(max_pages=limit)
    assert len(hits) == (1 if limit == 1 else 2)
    if limit != 1:
        assert run["status"] == "succeeded" and run["records"] == 2
    method = tmp_path / "method.yaml"
    before = _snapshot(tmp_path / "sender-work")
    with pytest.raises(ValueError):
        _capture(task, run["run_id"], method)
    assert not method.exists() and before == _snapshot(tmp_path / "sender-work")


@pytest.mark.parametrize(("stage", "key"), [
    ("setup", "cursor_method"), ("fetch", "builtin_http_get"), ("extract", "builtin_json"),
    ("crawl", "effective_max_pages"), ("discover", "next_cursor_sha256"), ("export_input", "output_receipts"),
])
def test_incomplete_or_old_receipt_never_falls_back_to_current_config(api, tmp_path, stage, key):
    task, _, hits = api
    run = ApplicationService(task).run()
    workspace = tmp_path / "sender-work"
    # Negative test only: remove one observation from a disposable synthetic run.
    with closing(sqlite3.connect(workspace / "state.sqlite3")) as db, db:
        row = db.execute("SELECT rowid,payload_json FROM stage_checkpoints WHERE stage=? AND run_id=? "
                         "AND json_type(payload_json,?) IS NOT NULL LIMIT 1",
                         (stage, run["run_id"], "$." + key)).fetchone()
        assert row is not None
        payload = json.loads(row[1])
        del payload[key]
        db.execute("UPDATE stage_checkpoints SET payload_json=? WHERE rowid=?", (json.dumps(payload), row[0]))
    before = _snapshot(workspace)
    method = tmp_path / "templates" / "cursor.yaml"
    with pytest.raises(ValueError):
        _capture(task, run["run_id"], method)
    assert before == _snapshot(workspace) and not method.parent.exists() and len(hits) == 2


def test_private_or_unapproved_workflow_options_are_not_silently_dropped(api, tmp_path):
    task, _, hits = api
    marker = "private-sentinel"
    for section, extra in (
        ("project", {"notifications": {"webhook_token_ref": marker}}),
        ("source", {"headers": {"Authorization": marker}}),
        ("source", {"params": {"q": "query", "access_token": marker}}),
        ("source", {"pagination": {"type": "cursor", "next_path": "$.next", "parameter": "cursor", "token": marker}}),
        ("http", {"login": {"fields": {"password": marker}}}),
        ("session", {"persist_cookies": True, "name": marker}),
        ("updates", {"notifications": {"enabled": False, "webhook_token_ref": marker}}),
        ("storage", {"records": {"backends": [{"destination": marker}]}}),
        ("auth", {"provider": marker}),
        ("extract", {"fields": {"id": {"path": "api_key"}}}),
        ("egress", {"allowed_domains": []}),
        ("crawl", {"allow_write_patterns": [marker]}),
        ("other", {"token": marker}),
    ):
        config = load_config(task)
        config.raw.setdefault(section, {}).update(extra)
        with pytest.raises(ValueError) as exc:
            _project(config)
        assert marker not in str(exc.value)
    assert not hits and not (tmp_path / "sender-work").exists()



def _selected_receiver(tmp_path, task, url):
    from omnicrawler.templates.template_catalog import TemplateCatalog

    source = tmp_path / "templates" / "method.yaml"
    outcome = ApplicationService(task).run()
    _capture(task, outcome["run_id"], source)
    catalog = TemplateCatalog(source.parent)
    record = catalog.get("user/cursor")
    assert record is not None
    return catalog, record, {"seed_url_1": url, "approved_domain": "127.0.0.1", "param_q": "new"}


def test_separate_receiver_requires_its_own_access_and_matching_trial(api, tmp_path):
    from omnicrawler.services.template_receiver import prepare_receiver, save_receiver

    task, url, hits = api
    catalog, record, params = _selected_receiver(tmp_path, task, url)
    original = record.path.read_bytes(), task.read_bytes(), _snapshot(tmp_path / "sender-work")
    target = tmp_path / "chosen" / "receiver.yaml"
    target.parent.mkdir()
    draft = prepare_receiver(catalog, record, params, target, current_workspace=tmp_path / "sender-work")
    assert draft.endpoint == url and draft.max_pages == 5
    for result in (False, None, 1):
        with pytest.raises(ValueError, match="授权"):
            save_receiver(draft, access_confirmed=result)
    assert len(hits) == 2 and not target.exists() and not draft.workspace.exists()
    assert save_receiver(draft, access_confirmed=True) == target
    assert draft.workspace.is_absolute() and not list(draft.workspace.iterdir())
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    binding = raw["project"]["template_binding"]
    assert binding["kind"] == "formal_rest_cursor_v1"
    assert binding["method_sha256"] == record.config["template"]["acceptance_reference"]["method_sha256"]
    assert binding["historical_reference_only"] is True
    assert not raw["http"].get("allow_private_network")
    assert raw["plugins"] == {"paths": [], "enabled_market_plugins": []}
    assert raw["source"]["params"] == {"q": "new"}
    raw["http"].update(allow_private_network=True, delay_seconds=0)  # Only this isolated receiver.
    target.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="试跑"):
        ApplicationService(target).run()
    assert len(hits) == 2
    assert ApplicationService(target).sample(pages=2)["ok"]
    snapshot = tmp_path / "configs" / "worker.yaml"
    snapshot.parent.mkdir()
    snapshot.write_bytes(target.read_bytes())
    assert load_config(target).workspace == load_config(snapshot).workspace == draft.workspace
    with pytest.raises(ValueError, match="试跑"):
        ApplicationService(snapshot).run(max_pages=1)
    snapshot.write_text(yaml.safe_dump({**raw, "egress": {**raw["egress"], "maximum_requests": 120}}), encoding="utf-8")
    with pytest.raises(ValueError, match="试跑"):
        ApplicationService(snapshot).run(resume=True)
    snapshot.write_bytes(target.read_bytes().replace(url.encode(), (url + "-another").encode()))
    with pytest.raises(ValueError, match="重新绑定"):
        ApplicationService(snapshot).sample(pages=2)
    assert len(hits) == 4
    snapshot.write_bytes(target.read_bytes())
    second = ApplicationService(snapshot).run()
    assert _items(second) == [(1, "new"), (2, "new")]
    assert second["execution"]["bound_to_trial"] is True
    assert hits[2:] == [("new", ""), ("new", "last-page")] * 2
    assert original == (record.path.read_bytes(), task.read_bytes(), _snapshot(tmp_path / "sender-work"))


def test_receiver_rechecks_selected_file_and_reserves_workspace_and_yaml(api, tmp_path):
    from omnicrawler.services.template_receiver import prepare_receiver, save_receiver

    task, url, hits = api
    catalog, record, params = _selected_receiver(tmp_path, task, url)
    target = tmp_path / "task.yaml"
    old = tmp_path / "sender-work"
    for path in (old / "wrong.yaml", record.path, task):
        with pytest.raises(ValueError):
            prepare_receiver(catalog, record, params, path, current_workspace=old)
    draft = prepare_receiver(catalog, record, params, target, current_workspace=old)
    assert not draft.workspace.exists()
    draft.workspace.mkdir(exist_ok=True)
    previous = draft.workspace / "worker-session.json"
    previous.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        save_receiver(draft, access_confirmed=True)
    assert not target.exists() and previous.read_bytes() == b"old"
    draft = prepare_receiver(catalog, record, params, target, current_workspace=old)
    target.write_bytes(b"first writer")
    with pytest.raises(FileExistsError):
        save_receiver(draft, access_confirmed=True)
    assert target.read_bytes() == b"first writer" and not draft.workspace.exists()
    draft = prepare_receiver(catalog, record, params, tmp_path / "fresh.yaml", current_workspace=old)
    record.path.write_text("project: {name: different}", encoding="utf-8")
    with pytest.raises(ValueError, match="重新选择"):
        save_receiver(draft, access_confirmed=True)
    assert len(hits) == 2 and not draft.destination.exists() and not draft.workspace.exists()


def test_method_checksum_cannot_grant_access_or_enter_default_values(api, tmp_path):
    from omnicrawler.core.utils import json_text
    from omnicrawler.services.template_receiver import prepare_receiver, receiver_inputs

    task, url, hits = api
    catalog, record, params = _selected_receiver(tmp_path, task, url)
    target = tmp_path / "receiver.yaml"
    original = record.path.read_bytes()
    for case in ("defaults", "private", "plugin", "disabled"):
        content = yaml.safe_load(original)
        if case == "defaults":
            content["template"]["placeholders"]["approved_domain"]["default"] = "127.0.0.1"
        elif case == "private":
            content["http"]["allow_private_network"] = True
        elif case == "plugin":
            content["plugins"]["enabled_market_plugins"] = ["other"]
        else:
            content["egress"]["enabled"] = False
        reference = content["template"]["acceptance_reference"]
        reference.pop("method_sha256")
        reference["method_sha256"] = hashlib.sha256(json_text(content).encode()).hexdigest()
        record.path.write_text(yaml.safe_dump(content), encoding="utf-8")
        catalog.discover(refresh=True)
        altered = catalog.get("user/cursor")
        assert altered is not None
        if case == "defaults":
            with pytest.raises(ValueError, match="不接受预设值"):
                receiver_inputs(altered)
        with pytest.raises(ValueError):
            prepare_receiver(catalog, altered, params, target, current_workspace=tmp_path / "sender-work")
    assert len(hits) == 2 and not target.exists()


def test_nonformal_template_keeps_the_ordinary_renderer(tmp_path):
    from omnicrawler.services.template_receiver import render_task
    from omnicrawler.templates.evidence import requires_formal_trial, template_binding
    from omnicrawler.templates.template_catalog import TemplateCatalog

    raw = {"template": {"id": "local/trial", "acceptance_reference": {"historical_reference_only": True},
                        "placeholders": {"topic": {"type": "string", "default": "demo"}}},
           "project": {"name": "old"}, "source": {"kind": "rest", "params": {"q": "{{topic}}"}}}
    (tmp_path / "ordinary.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    catalog = TemplateCatalog(tmp_path)
    record = catalog.get("local/trial")
    assert record is not None
    ordinary = render_task(catalog, record, {}, tmp_path / "unused.yaml", force=True)
    expected = catalog.render("local/trial", {})
    expected["project"].update(template_id="local/trial", template_binding=template_binding(record, {}))
    assert ordinary == expected and not requires_formal_trial(ordinary)


@pytest.mark.parametrize("approve", [False, True])
def test_template_library_saves_a_separate_receiver_before_native_worker(api, tmp_path, monkeypatch, approve):
    import contextlib
    import os
    import time
    from unittest.mock import Mock

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    qt = pytest.importorskip("PySide6.QtWidgets")
    from omnicrawler.gui.core.config_model import CrawlConfig
    from omnicrawler.gui.core.template_loader import TemplateLoader
    from omnicrawler.gui.delegates.config_manager import ConfigManager
    from omnicrawler.gui.template_library_dialog import TemplateLibraryDialog
    from omnicrawler.gui.views.template_parameters import TemplateParametersDialog
    from omnicrawler.runtime.execution_backend import LocalWorkerBackend

    app = qt.QApplication.instance() or qt.QApplication([])
    task, url, hits = api
    _catalog, record, params = _selected_receiver(tmp_path, task, url)
    original = record.path.read_bytes(), task.read_bytes(), _snapshot(tmp_path / "sender-work")
    target = tmp_path / "receiver.yaml"
    window = qt.QWidget()
    model = CrawlConfig(workspace=str(tmp_path / "sender-work"))
    window._config, window._config_path, window._project_root = model, task, tmp_path
    window._template_loader = TemplateLoader(record.path.parent)
    manager = ConfigManager(window)
    editor = Mock()
    window._yaml_editor = editor
    opened = Mock()
    warning = Mock()
    monkeypatch.setattr(manager, "_open_recent", opened)
    monkeypatch.setattr(qt.QMessageBox, "warning", warning)

    def select(dialog):
        assert dialog._list.count() == 1 and dialog._find(dialog._list.currentItem()).formal_method_digest
        assert dialog._select_button.text() != ""
        dialog._select_button.click()
        return dialog.result()

    def fill(dialog):
        assert all(not widget.text() for widget in dialog.inputs.values())
        for key, value in params.items():
            dialog.inputs[key].setText(value)
        return qt.QDialog.DialogCode.Accepted

    def decide(box):
        assert url in box.informativeText()
        assert box.defaultButton() == box.button(qt.QMessageBox.StandardButton.Cancel)
        return qt.QMessageBox.StandardButton.Yes if approve else qt.QMessageBox.StandardButton.Cancel

    monkeypatch.setattr(TemplateLibraryDialog, "exec", select)
    monkeypatch.setattr(TemplateParametersDialog, "exec", fill)
    monkeypatch.setattr(qt.QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))
    monkeypatch.setattr(qt.QMessageBox, "exec", decide)
    monkeypatch.setattr(qt.QMessageBox, "question", lambda *_: qt.QMessageBox.StandardButton.Yes)
    manager.show_template_library()
    warning.assert_not_called()
    assert window._config is model and window._config_path == task
    editor.flush_pending_edit.assert_not_called()
    assert len(hits) == 2  # Dialogs and saving cannot send requests.
    assert target.exists() is approve
    window.close()
    app.processEvents()
    if not approve:
        opened.assert_not_called()
        assert not list(tmp_path.glob("cursor-*"))
        return
    opened.assert_called_once_with(str(target))
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    raw["http"].update(allow_private_network=True, delay_seconds=0)  # Explicit synthetic receiver only.
    target.write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert ApplicationService(target).sample(pages=2)["ok"]
    backend = LocalWorkerBackend()
    try:
        response = backend.start(target)
        assert backend.session is not None and backend.session.pid != os.getpid()
        deadline = time.monotonic() + 25
        while response.get("status") not in {"succeeded", "partial", "failed", "cancelled"} and time.monotonic() < deadline:
            time.sleep(0.05)
            response = backend.status()
        assert response.get("status") == "succeeded", response
        assert response["execution"]["bound_to_trial"] is True
        assert _items(response) == [(1, "new"), (2, "new")]
        assert len(hits) == 6
    finally:
        with contextlib.suppress(Exception):
            backend.shutdown()
    assert original == (record.path.read_bytes(), task.read_bytes(), _snapshot(tmp_path / "sender-work"))


def test_saved_task_tools_capture_only_the_selected_formal_delivery(api, tmp_path, monkeypatch):
    """Real sender entry point; approving a method is not approving a new run."""
    import time

    qt = pytest.importorskip("PySide6.QtWidgets")
    from omnicrawler.gui.views import task_tools
    from omnicrawler.services.template_receiver import prepare_receiver, save_receiver
    from omnicrawler.templates.template_catalog import TemplateCatalog

    task, url, hits = api
    run = ApplicationService(task).run()
    assert _items(run) == [(1, "private-term"), (2, "private-term")]
    original = task.read_bytes(), _snapshot(tmp_path / "sender-work")
    target = tmp_path / "templates" / "method.yaml"
    target.parent.mkdir()
    app = qt.QApplication.instance() or qt.QApplication([])
    parent = qt.QWidget()
    state = {"token": "saved"}
    window = task_tools.TaskToolsDialog(task, lambda: task, lambda: state["token"],
                                       lambda: pytest.fail("must not change the current task"), parent)
    window.show()
    window.tabs.setCurrentWidget(window.template_id.parentWidget())
    window.template_id.setText("user/cursor")
    window.template_output.setText(str(target))
    window.formal_run_id.setText(run["run_id"])
    save = next(b for b in window._buttons if b.text() == task_tools._("从正式交付另存为专用爬虫"))
    approvals = []
    edits = []

    def approve(box):
        assert box.defaultButton() == box.button(qt.QMessageBox.StandardButton.Cancel)
        assert str(target) in box.informativeText() and "private-term" not in box.informativeText()
        approvals.append(window.formal_run_id.text())
        if edits:
            edits.pop()()
        return qt.QMessageBox.StandardButton.Yes

    monkeypatch.setattr(qt.QMessageBox, "exec", approve)

    def attempt(change=None):
        save.click()
        worker = window._worker
        assert worker is not None
        assert worker.wait(10000)
        if change:
            change()
        deadline = time.monotonic() + 2
        while window._worker is not None and time.monotonic() < deadline:
            app.processEvents()
        assert window._worker is None and window.tabs.isEnabled()
        assert len(hits) == 2
        return window.result_view.toPlainText()

    try:
        edits.append(lambda: state.update(token="edited"))
        save.click()
        assert window._worker is None and not target.exists()
        state["token"] = "saved"
        delivery = Path(run["export"]["files"]["jsonl"])
        saved = delivery.read_bytes()
        edits.append(lambda: delivery.write_bytes(b"replaced"))
        assert "交付" in attempt() and not target.exists()
        delivery.write_bytes(saved)
        window.formal_run_id.setText("f" * 32)
        attempt()
        window.formal_run_id.setText(run["run_id"])
        attempt(lambda: state.update(token="edited"))
        state["token"] = "saved"
        attempt(lambda: task.write_bytes(original[0] + b"\n# changed\n"))
        task.write_bytes(original[0])
        assert not target.exists()
        changed = tmp_path / "wrong.yaml"
        attempt(lambda: window.template_output.setText(str(changed)))
        assert not changed.exists() and not target.exists()
        window.template_output.setText(str(target))
        attempt(window.reject)
        assert not target.exists()
        window.show()
        attempt(lambda: target.write_bytes(b"new occupant"))
        assert target.read_bytes() == b"new occupant"
        target.unlink()
        result = attempt()
        assert approvals == [run["run_id"]] * 2 + ["f" * 32] + [run["run_id"]] * 6
        payload = target.read_text(encoding="utf-8")
        assert all(s not in payload for s in ("sender-work", "sender-private-name", "private-term",
                                              "127.0.0.1", "last-page", "allow_private_network: true"))
        reference = yaml.safe_load(payload)["template"]["acceptance_reference"]
        assert reference["historical_reference_only"] and reference["plan_hash"] == run["plan_hash"]
        assert all(s in result for s in ("seed_url_1", "approved_domain", "param_q", "试跑"))
        catalog = TemplateCatalog(target.parent)
        record = catalog.get("user/cursor")
        assert record is not None
        dest = tmp_path / "other.yaml"
        params = {"seed_url_1": url, "approved_domain": "127.0.0.1", "param_q": "changed"}
        draft = prepare_receiver(catalog, record, params, dest, current_workspace=tmp_path / "sender-work")
        with pytest.raises(ValueError, match="授权"):
            save_receiver(draft, access_confirmed=False)
        assert not dest.exists() and not draft.workspace.exists()
        save_receiver(draft, access_confirmed=True)
        receiver = yaml.safe_load(dest.read_bytes())
        assert not receiver["http"].get("allow_private_network")
        receiver["http"].update(allow_private_network=True, delay_seconds=0)  # Authorize only this test server.
        dest.write_text(yaml.safe_dump(receiver), encoding="utf-8")
        service = ApplicationService(dest)
        with pytest.raises(ValueError, match="试跑"):
            service.run()
        assert len(hits) == 2
        assert service.sample(pages=2)["ok"]
        assert _items(service.run()) == [(1, "changed"), (2, "changed")]
        assert hits[2:] == [("changed", ""), ("changed", "last-page")] * 2
        assert target.read_text(encoding="utf-8") == payload
        assert (task.read_bytes(), _snapshot(tmp_path / "sender-work")) == original
    finally:
        window.close()
        parent.close()
        app.processEvents()
