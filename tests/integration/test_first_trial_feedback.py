"""Real read-only loopback trial plus the desktop's existing feedback and repair controls."""
from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from omnicrawler.cli import main


@pytest.fixture
def task(tmp_path):
    # Put the gap beyond both GUI and CLI example windows. All values are synthetic.
    rows = [{"id": n, "price": n, "available": bool(n % 2), "nullable": None, "note": "example"}
            for n in range(7)]
    rows[-1].pop("price")
    rows[-2]["note"] = None
    rows[-1]["note"] = "not-in-the-preview"
    requests = []

    class Local(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            requests.append(self.path)
            if self.path == "/robots.txt":
                content = b"User-agent: *\nAllow: /\n"
                mime = "text/plain"
            else:
                assert self.path == "/items.json"
                content = json.dumps({"items": rows}).encode()
                mime = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Local) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield tmp_path / "task.yaml", f"http://127.0.0.1:{server.server_port}/items.json", requests, rows
        finally:
            server.shutdown()
            thread.join(timeout=3)


def _sample(task, capsys, *, required):
    path, url, requests, _rows = task
    fields = {
        "id": {"path": "id", "required": True},
        "price": {"path": "price", "required": required, "type": "integer"},
        "available": {"path": "available"},
        "nullable": {"path": "nullable", "required": True, "type": "text", "strict_json": True, "nullable": True},
        "note": {"path": "note"},
    }
    path.write_text(json.dumps({
        "project": {"name": "first trial", "workspace": "work"},
        "source": {"kind": "rest", "seeds": [url]},
        "http": {"allow_private_network": True, "delay_seconds": 0},
        "crawl": {"max_pages": 1},
        "task": {"requested_fields": ["price", "available"]},
        "extract": {"mode": "json", "item_path": "$.items[*]", "deduplicate_by": ["id"], "fields": fields},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }), encoding="utf-8")
    code: int | str | None = 0
    capsys.readouterr()
    try:
        main(["sample", "-c", str(path), "--pages", "1"])
    except SystemExit as exc:
        code = exc.code
    result = json.loads(capsys.readouterr().out)
    assert requests.count("/items.json") == 1
    assert (code == 0) is result["ok"]
    return result


@pytest.mark.parametrize("required", [False, True])
def test_retained_field_coverage_distinguishes_missing_invalid_and_permitted_null(task, capsys, required):
    result = _sample(task, capsys, required=required)
    sample = result["sample"]
    assert result["ok"] is not required and sample["accepted"] is not required
    assert sample["decision"] == ("missing_required" if required else "matched")
    assert len(sample["preview"]) == 5 and all("price" in record for record in sample["preview"])
    coverage = sample["field_coverage"]
    assert coverage["records"] == 7
    stats = {field["name"]: field for field in coverage["fields"]}
    assert stats["price"]["requested"] is True and stats["price"]["required"] is required
    assert (stats["price"]["present"], stats["price"]["missing"], stats["price"]["valid"]) == (6, 1, 6)
    assert stats["available"]["valid"] == stats["id"]["valid"] == 7
    assert stats["note"]["missing"] == 0 and stats["note"]["nulls"] == 1 and stats["note"]["valid"] == 6
    assert stats["nullable"]["valid"] == stats["nullable"]["nulls"] == 7
    assert sample["preview"][0]["available"] is False and sample["preview"][0]["price"] == 0
    assert "not-in-the-preview" not in json.dumps(result)
    for key in ("report", "acceptance_reference"):
        document = Path(result[key]).read_text(encoding="utf-8")
        assert "field_coverage" not in document and "not-in-the-preview" not in document
    assert not (task[0].parent / "work" / "state.sqlite3").exists()


def test_duplicate_candidates_do_not_inflate_retained_or_valid_counts(task, capsys):
    *_, rows = task
    rows[4]["price"] = "not-a-number"
    rows.append(dict(rows[0]))
    sample = _sample(task, capsys, required=False)["sample"]
    assert next(stat["total"] for stat in sample["quality"] if stat["field_name"] == "price") == 8
    coverage = sample["field_coverage"]
    price = next(stat for stat in coverage["fields"] if stat["name"] == "price")
    assert coverage["records"] == 7
    assert (price["present"], price["missing"], price["valid"]) == (6, 1, 5)


@pytest.mark.parametrize("required", [False, True])
def test_one_click_from_real_trial_gap_to_existing_field_editor(task, capsys, monkeypatch, required):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QSettings, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui import i18n, settings
    from omnicrawler.gui.core.config_serializer import load_yaml
    from omnicrawler.gui.views.task_canvas import TaskCanvas
    from omnicrawler.gui.views.task_canvas_logic import crawl_fingerprint

    app = QApplication.instance() or QApplication([])
    i18n.set_language("zh_CN")
    monkeypatch.setattr(settings, "make_qsettings",
                        lambda *args: QSettings(str(task[0].parent / "gui.ini"), QSettings.Format.IniFormat))
    result = _sample(task, capsys, required=required)
    model = load_yaml(task[0])
    canvas = TaskCanvas(model, project_root=str(task[0].parent))
    try:
        canvas._collapse_section(canvas._fields_section, True)
        canvas.set_trial_result(result["ok"], "只读试跑", result["sample"],
                                input_fingerprint=crawl_fingerprint(model))
        text = canvas._trial_preview.text()
        assert "本次留存" in text and "不代表整站" in text and "6/7" in text and "缺键 1" in text
        assert "price" in text and "null 7" in text and "not-in-the-preview" not in text
        assert canvas._run_btn.isEnabled() is not required
        assert not canvas._fix_fields_btn.isHidden() and canvas._fields_section.collapsed()
        QTest.mouseClick(canvas._fix_fields_btn, Qt.MouseButton.LeftButton)
        assert not canvas._fields_section.collapsed()
        # Old asynchronous results must not advise editing the new task or
        # offer the optional-field green light after the rules changed.
        previous = crawl_fingerprint(model)
        model.seed_urls = [task[1] + "?different"]
        canvas.set_trial_result(result["ok"], "旧结果", result["sample"], input_fingerprint=previous)
        assert not canvas._run_btn.isEnabled() and canvas._fix_fields_btn.isHidden()
        assert canvas._trial_preview.isHidden() and "旧" in canvas._trial_result_label.text()
    finally:
        canvas.close()
        app.processEvents()


@pytest.mark.parametrize("answer", ["Yes", "No", "Cancel", "stale", "switched", "newer"])
def test_optional_question_only_changes_one_draft_rule_after_confirmation(task, capsys, monkeypatch, answer):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QSettings, Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox

    from omnicrawler import sdk
    from omnicrawler.gui import i18n, settings
    from omnicrawler.gui.core.config_model import CrawlConfig
    from omnicrawler.gui.core.config_serializer import load_yaml, to_yaml
    from omnicrawler.gui.views.task_canvas import TaskCanvas
    from omnicrawler.gui.views.task_canvas_logic import crawl_fingerprint

    app = QApplication.instance() or QApplication([])
    i18n.set_language("zh_CN")
    path, _url, requests, rows = task
    monkeypatch.setattr(settings, "make_qsettings",
                        lambda *args: QSettings(str(path.parent / "gui.ini"), QSettings.Format.IniFormat))
    result = _sample(task, capsys, required=False)
    sample = result["sample"]
    original = path.read_bytes()
    model = load_yaml(path)
    canvas = TaskCanvas(CrawlConfig(), project_root=str(path.parent))
    canvas._ai_plan_enabled = False
    canvas.load_config(model)
    try:
        fingerprint = crawl_fingerprint(model)
        before = to_yaml(model, include_generated_header=False)
        canvas.set_trial_result(True, "read-only", sample, input_fingerprint=fingerprint)
        button = canvas._field_question_btn
        assert not button.isHidden() and canvas._run_btn.isEnabled()
        assert "price" in button.text() and "7" in button.text() and "1" in button.text()
        assert "example" not in button.text()
        assert to_yaml(model, include_generated_header=False) == before
        actions = []
        canvas.save_requested.connect(lambda: actions.append("save"))
        canvas.trial_run_requested.connect(lambda: actions.append("trial"))
        canvas.run_requested.connect(lambda: actions.append("run"))
        canvas.config_changed.connect(lambda: actions.append("edit"))
        history = list(canvas._trial_history)
        dialogs = []

        def respond():
            box = QApplication.activeModalWidget()
            if isinstance(box, QMessageBox):
                dialogs.append((box.text(), box.defaultButton() is box.button(QMessageBox.StandardButton.Cancel)))
                if answer == "stale":
                    model.seed_urls = [model.seed_urls[0] + "?edited"]
                elif answer == "switched":
                    model.task_id = "another-task"
                elif answer == "newer":
                    canvas.set_trial_result(True, "new trial", {**sample, "run_id": "c" * 32},
                                            input_fingerprint=fingerprint)
                clicked = "Yes" if answer in {"stale", "switched", "newer"} else answer
                box.button(getattr(QMessageBox.StandardButton, clicked)).click()

        canvas.set_locked(True)
        assert not button.isEnabled()
        canvas.set_locked(False)
        QTimer.singleShot(0, respond)
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert len(dialogs) == 1 and dialogs[0][1] and "本次" in dialogs[0][0]
        assert "example" not in dialogs[0][0] and "not-in-the-preview" not in dialogs[0][0]
        assert path.read_bytes() == original and requests.count("/items.json") == 1
        assert actions == (["edit"] if answer == "Yes" else [])
        if answer == "newer":
            assert canvas._trial_history[:-1] == history and canvas.trial_matches_fields()
            assert not button.isHidden() and to_yaml(model, include_generated_header=False) == before
            return
        assert canvas._trial_history == history
        required = {f.name for f in model.fields if f.required}
        if answer != "Yes":
            assert required == {"id", "nullable"}
            if answer not in {"stale", "switched"}:
                assert to_yaml(model, include_generated_header=False) == before and canvas.trial_matches_fields()
                assert button.isHidden()
                canvas.set_trial_result(True, "again", {**sample, "run_id": "b" * 32}, input_fingerprint=fingerprint)
                assert button.isHidden() is (answer == "No")
            else:
                assert not canvas.trial_matches_fields() and canvas._trial_preview.isHidden()
            return
        assert required == {"id", "nullable", "price"}
        assert button.isHidden() and not canvas.trial_matches_fields() and not canvas._run_btn.isEnabled()
        pending = path.with_name("user-reviewed.yaml")
        pending.write_text(to_yaml(model), encoding="utf-8")
        verified = sdk.sample(pending, pages=1)
        assert not verified["ok"] and verified["sample"]["decision"] == "missing_required"
        rows[-1]["price"] = 0
        verified = sdk.sample(pending, pages=1)
        assert verified["ok"] and verified["sample"]["decision"] == "matched"
        canvas.set_trial_result(True, "validated", verified["sample"], input_fingerprint=crawl_fingerprint(model))
        assert canvas.trial_matches_fields() and button.isHidden()
        assert path.read_bytes() == original and requests.count("/items.json") == 3
    finally:
        canvas.close()
        app.processEvents()
