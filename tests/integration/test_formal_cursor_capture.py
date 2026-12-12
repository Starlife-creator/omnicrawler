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
