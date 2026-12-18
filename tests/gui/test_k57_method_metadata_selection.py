"""Exercise the same actual bundled method at the Qt, CLI, and public SDK entry points."""
from __future__ import annotations

import copy
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QFormLayout, QMessageBox, QScrollArea

from omnicrawler import sdk
from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.core.paper_metadata import PARAMETERS, TEMPLATE_ID
from omnicrawler.gui.core.config_serializer import load_yaml, save_yaml
from omnicrawler.gui.i18n import get_current_language, set_language
from omnicrawler.gui.views.template_parameters import TemplateParametersDialog
from omnicrawler.services.template_receiver import (
    bound_method_parameters,
    builtin_method,
    normalize_method_edits,
    normalize_method_inputs,
    render_task,
    update_builtin_method,
)
from omnicrawler.templates.template_catalog import bundled_template_catalog


def render_from_widgets(qapp, template_id, params, target):
    catalog = bundled_template_catalog()
    record = catalog.get(template_id)
    method = builtin_method(record)
    dialog = TemplateParametersDialog(record.metadata.placeholders, {},
                                      validate=lambda data: normalize_method_inputs(record, method, data))
    try:
        for name, value in params.items():
            control = dialog.inputs[name]
            if isinstance(value, list):
                value = json.dumps(value)
            if name == "result_group":
                control.setCurrentIndex(control.findData(value))
            else:
                control.setText(value)
        return render_task(catalog, record, dialog.values(), target)
    finally:
        dialog.close()
        dialog.deleteLater()
        qapp.processEvents()


def render_from_command(template_id, params, path):
    argv = ["templates", "render", template_id, "-o", str(path)]
    for name, value in params.items():
        value = json.dumps(value) if isinstance(value, list) else value
        argv += ["--set", f"{name}={value}"]
    main(argv)
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@contextmanager
def serve_fixture(papers, *, response=None):
    requests = []
    payload = json.dumps({"papers": papers}).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path == "/robots.txt":
                body, content_type = b"User-agent: *\nAllow: /\n", "text/plain"
            elif self.path == "/owned-papers":
                body, content_type = payload, "application/json"
            else:
                self.send_error(404)
                return
            status = 200
            extra = {}
            if self.path == "/owned-papers" and response is not None:
                status, body, content_type, extra = response["values"]
            self.send_response(status)
            for header, value in extra.items():
                self.send_header(header, value)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/owned-papers", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


@pytest.mark.parametrize(("template_id", "leaf", "choice"), [
    ("scenarios/product-changes", "item_path", "$.sale_items[*]"),
    ("scenarios/paper-evidence", "item_selector", ".record.focus"),
])
def test_stock_method_typed_across_qt_cli_sdk(qapp, tmp_path, monkeypatch, template_id, leaf, choice):
    monkeypatch.chdir(tmp_path)
    params = {"seed_url": " https://example.invalid/owned ", "result_group": choice}
    rendered = render_from_widgets(qapp, template_id, params, tmp_path)
    assert rendered == sdk.render_builtin_method(template_id, params)
    assert rendered == render_from_command(template_id, params, tmp_path / "cli.yaml")
    assert rendered["source"]["seeds"] == ["https://example.invalid/owned"]
    assert type(rendered["extract"][leaf]) is str and rendered["extract"][leaf] == choice
    method, recovered = bound_method_parameters(rendered)
    assert method.leaf == leaf and recovered == {"result_group": choice}
    with pytest.raises(ValueError, match="outside enum"):
        update_builtin_method(rendered, {"result_group": "unsafe replacement"})
    assert rendered["extract"][leaf] == choice


def test_metadata_keyboard_large_font_and_english(qapp):
    record = bundled_template_catalog().get(TEMPLATE_ID)
    method = builtin_method(record)
    old_language = get_current_language()
    set_language("en_US")
    dialog = TemplateParametersDialog(method.declarations, {}, validate=lambda data: normalize_method_edits(method, data))
    try:
        form = dialog.findChild(QFormLayout)
        scroll = dialog.findChild(QScrollArea)
        font = dialog.font()
        font.setPointSizeF(20)
        dialog.setFont(font)
        dialog.resize(540, 360)
        dialog.show()
        dialog.activateWindow()
        qapp.processEvents()
        first, last, dois = (dialog.inputs[key] for key in PARAMETERS)
        assert [form.labelForField(w).text() for w in (first, last, dois)] == [
            "Publication date from *", "Publication date through *", "DOI list *",
        ]
        assert all(form.labelForField(w).buddy() is w and w.isVisible()
                   and w.font().pointSizeF() == 20 for w in (first, last, dois))
        first.setFocus(Qt.FocusReason.TabFocusReason)
        QTest.keyClicks(first, "2026-01-01")
        QTest.keyClick(first, Qt.Key.Key_Tab)
        assert qapp.focusWidget() is last
        QTest.keyClicks(last, "2026-12-31")
        QTest.keyClick(last, Qt.Key.Key_Tab)
        assert qapp.focusWidget() is dois
        QTest.keyClicks(dois, '["10.1234/EXAMPLE"]')
        assert scroll.widget().isVisible() and dialog.values()["doi_list"] == ["10.1234/example"]
        QTest.keyClick(dois, Qt.Key.Key_Return)
        assert dialog.result() == QDialog.DialogCode.Accepted
    finally:
        dialog.close()
        dialog.deleteLater()
        set_language(old_language)


@pytest.mark.parametrize("overrides", [
    {"published_from": "2026-02-29"},
    {"published_through": "2025-12-31"},
    {"doi_list": ["10.1234/one", "10.1234/ONE"]},
    {"doi_list": ["https://doi.org/10.1234/one"]},
])
def test_metadata_rejects_invalid_inputs_before_render(overrides):
    params = {"seed_url": "https://example.invalid", "published_from": "2026-01-01",
              "published_through": "2026-12-31", "doi_list": ["10.1234/one"]}
    with pytest.raises(ValueError):
        sdk.render_builtin_method(TEMPLATE_ID, {**params, **overrides})


def test_metadata_trial_binding_and_delivery(qapp, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    papers = [
        {"doi": "10.1234/One", "publication_date": "2026-01-15", "title": "Owned first"},
        {"doi": "10.1234/two", "publication_date": "2026-02-15", "title": "Owned second",
         "attachment": "/never-request.pdf"},
        {"doi": "10.1234/other", "publication_date": "2026-01-15", "title": "Owned out-of-scope"},
    ]
    with serve_fixture(papers) as (seed, requests):
        params = {"seed_url": seed, "published_from": "2026-01-15", "published_through": "2026-01-15",
                  "doi_list": ["10.1234/TWO", "10.1234/one"]}
        rendered = render_from_widgets(qapp, TEMPLATE_ID, params, tmp_path)
        assert rendered == sdk.render_builtin_method(TEMPLATE_ID, params)
        path = tmp_path / "task.yaml"
        assert rendered == render_from_command(TEMPLATE_ID, params, path)
        local = copy.deepcopy(rendered)
        # This is explicit authorization by the owner of THIS ephemeral test listener,
        # never a change to the default shown by the app or to external egress.
        local["http"].update(allow_private_network=True, delay_seconds=0)
        local["egress"] = {"allowed_domains": ["127.0.0.1"], "maximum_requests": 20}
        local["outputs"] = {"jsonl": True, "csv": False, "xlsx": False}
        local["incremental"] = {"archive_raw": False}
        path.write_text(yaml.safe_dump(local, allow_unicode=True), encoding="utf-8")
        save_yaml(load_yaml(path), path)
        assert load_config(path).section("extract")["paper_metadata"]["doi_list"] == ["10.1234/one", "10.1234/two"]
        plan_a = sdk.compile(path)["plan_hash"]
        trial_a = sdk.sample(path, pages=1)
        assert trial_a["ok"] and trial_a["sample"]["records"] == 1
        assert trial_a["sample"]["preview"] == [{k: papers[0][k] for k in ("doi", "publication_date", "title")}]
        assert not (load_config(path).workspace / "output" / "records.jsonl").exists()
        method, initial = bound_method_parameters(local)
        assert initial == {**{key: params[key] for key in PARAMETERS[:2]}, "doi_list": ["10.1234/one", "10.1234/two"]}
        change = {**initial, "published_from": "2026-02-15", "published_through": "2026-02-15"}
        alternate = update_builtin_method(local, change)
        assert all(alternate[key] == local[key] for key in ("source", "http", "egress", "outputs", "download"))
        assert update_builtin_method(alternate, change) == alternate
        for edited in (alternate, update_builtin_method(alternate, initial)):
            path.write_text(yaml.safe_dump(edited, allow_unicode=True), encoding="utf-8")
            assert sdk.compile(path)["plan_hash"] != plan_a
            before = len(requests)
            with pytest.raises(ValueError, match="试跑计划不一致"):
                sdk.run(path)
            assert len(requests) == before
        path.write_text(yaml.safe_dump(alternate, allow_unicode=True), encoding="utf-8")
        trial_b = sdk.sample(path, pages=1)
        assert trial_b["ok"] and trial_b["sample"]["records"] == 1
        assert trial_b["sample"]["preview"][0]["doi"] == "10.1234/two"
        final = sdk.run(path)
        assert final["status"] == "succeeded" and final["execution"]["bound_to_trial"]
        delivered = load_config(path).workspace / "output" / "records.jsonl"
        row, = [json.loads(line) for line in delivered.read_text(encoding="utf-8").splitlines()]
        assert row["data"] == {k: papers[1][k] for k in ("doi", "publication_date", "title")}
        assert set(requests) == {"/robots.txt", "/owned-papers"}
        assert all(requests.count(route) >= 1 for route in ("/robots.txt", "/owned-papers"))


def _check_metadata_response_custody(tmp_path, monkeypatch, wrong, reason):
    monkeypatch.chdir(tmp_path)
    valid = {"doi": "10.1234/one", "publication_date": "2026-02-05", "title": "Édition 版"}
    wire = json.dumps({"papers": [valid]}, ensure_ascii=False).encode("utf-16")
    response: dict[str, tuple[int, bytes, str, dict[str, str]]] = {
        "values": (200, wire, "application/vnd.owned.paper+json; charset=utf-16", {}),
    }
    with serve_fixture([valid], response=response) as (seed, requests):
        task = tmp_path / "task.yaml"
        local = sdk.render_builtin_method(TEMPLATE_ID, {
            "seed_url": seed, "published_from": "2026-02-05", "published_through": "2026-02-05",
            "doi_list": ["10.1234/one"],
        })
        local["http"].update(allow_private_network=True, delay_seconds=0, retries=0)
        local["egress"] = {"allowed_domains": ["127.0.0.1"], "maximum_requests": 20}
        local["outputs"] = {"jsonl": True, "csv": False, "xlsx": False}
        task.write_text(yaml.safe_dump(local, allow_unicode=True), encoding="utf-8")
        assert sdk.sample(task, pages=1)["ok"]
        ready = sdk.run(task)
        assert ready["status"] == "succeeded" and ready["records"] == 1
        workspace = load_config(task).workspace
        previous = workspace / "output" / "records.jsonl"
        output = workspace / "output"

        def published_files():
            return {item.relative_to(output): (item.read_bytes(), item.stat().st_mtime_ns)
                    for item in output.rglob("*") if item.is_file()}

        before = published_files()
        assert json.loads(previous.read_bytes())["data"] == valid
        for index, reply in enumerate(wrong):
            response["values"] = reply
            rejected = sdk.run(task)
            assert rejected["status"] == "failed" and rejected["records"] == 0, index
            assert rejected["export"]["delivery_outcome"] == {"status": "not_published", "reason": reason}, index
            assert published_files() == before, index
        assert set(requests) == {"/robots.txt", "/owned-papers"}
        assert not list(workspace.rglob("*.pdf"))


def test_metadata_wrong_content_never_replaces_delivery(tmp_path, monkeypatch):
    _check_metadata_response_custody(tmp_path, monkeypatch, [
        (200, b"%PDF-owned-fixture-not-a-document", "application/pdf", {}),
        (200, b"%PDF-owned-fixture-with-wrong-mime", "application/json", {}),
        (200, b'{"papers":[{"doi":"10.1234/one","title":"missing date"}]}', "application/json", {}),
    ], "collection_contract_mismatch")


def test_metadata_refused_redirect_cannot_replace_delivery(tmp_path, monkeypatch):
    _check_metadata_response_custody(tmp_path, monkeypatch, [
        (302, b"", "text/plain", {"Location": "/never-request.pdf"}),
    ], "paper_metadata_incomplete")


def test_metadata_warning_returns_to_incorrect_field(qapp):
    record = bundled_template_catalog().get(TEMPLATE_ID)
    method = builtin_method(record)
    old_language = get_current_language()
    set_language("en_US")
    dialog = TemplateParametersDialog(
        method.declarations,
        {"published_from": "2026-04-02", "published_through": "2026-03-01", "doi_list": ["10.1234/OWNED"]},
        validate=lambda values: normalize_method_edits(method, values),
    )
    warnings = []

    def close_owned_warning():
        for widget in qapp.topLevelWidgets():
            if isinstance(widget, QMessageBox) and widget.isVisible() and widget.parent() is dialog:
                warnings.append(widget.text())
                QTest.keyClick(widget, Qt.Key.Key_Return)
                return
        if dialog.isVisible():
            QTimer.singleShot(15, dialog, close_owned_warning)

    try:
        dialog.show()
        dialog.activateWindow()
        qapp.processEvents()
        end, doi = (dialog.inputs[key] for key in PARAMETERS[1:])
        QTimer.singleShot(15, dialog, close_owned_warning)
        doi.setFocus(Qt.FocusReason.TabFocusReason)
        QTest.keyClick(doi, Qt.Key.Key_Return)
        assert warnings == ["The end date cannot be earlier than the start date."]
        assert dialog.isVisible() and dialog.result() != QDialog.DialogCode.Accepted
        for _ in range(20):
            if qapp.focusWidget() is end:
                break
            QTest.qWait(10)
        # No test code moves focus onto the incorrect input after dismissing the warning.
        assert qapp.focusWidget() is end
        QTest.keyClick(end, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        QTest.keyClicks(end, "2026-04-02")
        QTest.keyClick(end, Qt.Key.Key_Tab)
        assert qapp.focusWidget() is doi
        QTest.keyClick(doi, Qt.Key.Key_Return)
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert dialog.values() == {"published_from": "2026-04-02", "published_through": "2026-04-02",
                                   "doi_list": ["10.1234/owned"]}
    finally:
        dialog.close()
        dialog.deleteLater()
        set_language(old_language)
