"""Use the real CLI and host facade, with only the optional plugin handle replaced."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from omnicrawler import cli
from omnicrawler.services import document_facade


def _document_stub(monkeypatch, replies):
    calls = []

    def run_operation(operation, payload):
        calls.append((operation, payload))
        return replies[operation]

    handle = SimpleNamespace(
        convertx_module=lambda: SimpleNamespace(OutputRule=SimpleNamespace),
        run_operation=run_operation,
    )
    monkeypatch.setattr(document_facade, "require_document", lambda _operation: handle)
    return calls


@pytest.mark.parametrize(("operation", "code", "message", "reason"), [
    ("convertx.convert", "plugin_failure", "ValueError: 无法读取所选格式", "internal_error"),
    ("convertx.preset", "plugin_failure", "KeyError: 未知 preset 'example'", "internal_error"),
    ("convertx.convert", "unsupported_operation", "convertx.convert", "plugin_invalid"),
])
@pytest.mark.parametrize("flags", [[], ["--quiet", "--json"]])
def test_explicit_failure_stops_before_success_handling(monkeypatch, capsys, operation, code, message, reason, flags):
    calls = _document_stub(monkeypatch, {
        operation: {"ok": False, "error": {"code": code, "message": message}},
    })
    preset = ["--preset", "example"] if operation == "convertx.preset" else []
    with pytest.raises(SystemExit) as stopped:
        cli.main(["convert", "--from", "input.csv", "--to", "output.jsonl", *preset, *flags])

    assert [name for name, _ in calls] == [operation]  # No conversion after a failed preset.
    captured = capsys.readouterr()
    reply = json.loads(captured.out)
    assert stopped.value.code == reply["exit_code"] == 1
    assert reply["ok"] is False and reply["operation"] == operation
    assert reply["error"]["code"] == code and reply["error"]["message"] == message
    assert "rows" not in reply and "转换完成" not in captured.err
    if "--json" in flags:
        assert reply["exit_reason"]["reason"] == reason
        assert reply["exit_reason"]["is_retryable"] is False
        assert message not in captured.err
    else:
        assert code in captured.err and message in captured.err


def test_unexpected_mapping_is_not_a_success_or_dumped_as_an_error(monkeypatch, capsys):
    _document_stub(monkeypatch, {"convertx.convert": {"ok": False, "error": {"details": "fixture-only detail"}}})
    with pytest.raises(SystemExit) as stopped:
        cli.main(["convert", "--from", "a.csv", "--to", "b.jsonl", "--quiet", "--json"])
    captured = capsys.readouterr()
    reply = json.loads(captured.out)
    assert stopped.value.code == 1 and reply["error"]["code"] == "invalid_plugin_reply"
    assert reply["exit_reason"]["reason"] == "plugin_invalid"
    assert "fixture-only detail" not in captured.out + captured.err


def test_returned_error_text_uses_cli_redaction(monkeypatch, capsys):
    _document_stub(monkeypatch, {"convertx.convert": {
        "ok": False,
        "error": {"code": "plugin_failure", "message": "bad path: https://example.invalid/?token=fixture-only"},
    }})
    with pytest.raises(SystemExit):
        cli.main(["convert", "--from", "a.csv", "--to", "b.jsonl", "--json"])
    captured = capsys.readouterr()
    assert "fixture-only" not in captured.out + captured.err
    assert json.loads(captured.out)["error"]["message"] == "bad path: https://example.invalid/?token=<redacted>"


@pytest.mark.parametrize(("status", "ok"), [("completed_with_errors", True), ("skipped", False)])
def test_native_success_objects_keep_the_existing_report(monkeypatch, capsys, status, ok):
    rows, columns = (2, ["id"]) if ok else (0, [])
    calls = _document_stub(monkeypatch, {
        "convertx.preset": SimpleNamespace(
            warnings=[], convert_kwargs={"table": "items"}, output_rule={"on_conflict": "skip"}, options={},
        ),
        "convertx.convert": SimpleNamespace(
            status=status, source_format=".csv", target_format=".jsonl", rows=rows, columns=columns,
            warnings=["fixture warning"], issues=[SimpleNamespace(code="sample", message="detail", severity="info")],
            output_path=None, extra={"written_records": None},
        ),
    })
    cli.main(["convert", "--from", "a.csv", "--to", "b.jsonl", "--preset", "sample", "--quiet", "--json"])
    reply = json.loads(capsys.readouterr().out)
    assert [name for name, _ in calls] == ["convertx.preset", "convertx.convert"]
    kwargs = calls[1][1]["kwargs"]
    assert kwargs["table"] == "items" and kwargs["output_rule"].on_conflict == "skip"
    assert reply == {
        "ok": ok, "status": status, "source_format": ".csv", "target_format": ".jsonl", "rows": rows,
        "written_records": None, "columns": columns, "warnings": ["fixture warning"],
        "issues": [{"code": "sample", "message": "detail", "severity": "info"}], "output": None,
        "extra": {"written_records": None},
    }
