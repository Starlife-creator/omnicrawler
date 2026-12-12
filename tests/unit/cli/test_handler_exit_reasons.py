"""Keep handler exits observable while legacy result codes migrate."""
from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from omnicrawler.cli import _json_envelope as envelope

# These legacy handlers derive an exit code from a report or delegate it.
# Keep the allowed sites explicit so a new unlabeled site fails the check.
_LEGACY_EXPIRES = date(2027, 3, 31)
_LEGACY_EXITS = Counter({
    ("_run_workbench", "workbench_main([])"): 1,
    ("_run_templates", "1"): 1,
    ("_run_templates", "0 if result.get('ok') else 1"): 1,
    ("_run_capabilities", "0 if report['ok'] else 1"): 1,
    ("_run_browser_kernels", "f'无法读取 catalog：{exc}'"): 1,
    ("_run_self_update", "code"): 1,
    ("_run_preflight", "0 if report['ok'] else 1"): 1,
    ("_run_regression", "0 if report['ok'] else 1"): 1,
    ("_run_doctor", "0 if report['ok'] else 1"): 1,
})


def test_handler_exit_sites_declare_valid_reasons() -> None:
    root = Path(__file__).resolve().parents[3]
    source = root / "src/omnicrawler/cli/_handlers.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    legacy: Counter[tuple[str, str]] = Counter()
    declared = 0
    for function in tree.body:
        if not isinstance(function, ast.FunctionDef):
            continue
        for node in ast.walk(function):
            if not isinstance(node, ast.Raise) or not isinstance(node.exc, ast.Call):
                continue
            callee = node.exc.func
            if not isinstance(callee, ast.Name) or callee.id != "SystemExit" or not node.exc.args:
                continue
            code = node.exc.args[0]
            if isinstance(code, ast.Constant) and code.value in (0, None):
                continue
            cause = node.cause
            if not isinstance(cause, ast.Call) or not isinstance(cause.func, ast.Name) or cause.func.id != "command_exit":
                legacy[function.name, ast.unparse(code)] += 1
                continue
            declared += 1
            reason = next(keyword.value for keyword in cause.keywords if keyword.arg == "reason")
            if isinstance(reason, ast.Constant):
                assert reason.value in envelope.EXIT_REASONS, f"{function.name}:{node.lineno}"

    assert declared > 0
    assert legacy == _LEGACY_EXITS
    assert not legacy or date.today() <= _LEGACY_EXPIRES


@pytest.mark.parametrize("custom_json", [False, True])
def test_policy_reason_overrides_retry_words(custom_json: bool, capsys) -> None:
    def handler(_args) -> None:
        if custom_json:
            print(json.dumps({"ok": False, "message": "429 / timeout"}))
        else:
            print("429 / timeout")
        raise SystemExit(1) from envelope.command_exit(reason="policy_blocked")

    with pytest.raises(SystemExit) as caught:
        envelope.run_with_envelope("fixture", handler, argparse.Namespace())
    assert caught.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    error = payload["exit_reason"] if custom_json else payload["error"]
    assert error["reason"] == "policy_blocked"
    assert error["is_retryable"] is False
    assert "security-report" in error["suggestion"]
    if custom_json:
        assert payload["message"] == "429 / timeout"


def test_reprocess_failed_summary_declares_a_nonretryable_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from omnicrawler.cli import _handlers
    from omnicrawler.cli._main import build_parser

    summary = {"status": "failed", "failures": 1, "export_refreshed": False}
    pipeline = MagicMock()
    pipeline.return_value.__enter__.return_value.reprocess_records.return_value = summary
    monkeypatch.setitem(sys.modules, "omnicrawler.pipeline", SimpleNamespace(Pipeline=pipeline))
    monkeypatch.setattr(_handlers, "load_config", lambda path: path)

    handler = _handlers.lookup("reprocess")
    assert handler is not None
    args = build_parser().parse_args(["reprocess", "-c", "unused.yaml"])
    with pytest.raises(SystemExit) as caught:
        envelope.run_with_envelope("reprocess", handler, args)
    assert caught.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    reason = payload.pop("exit_reason")
    assert payload == summary
    assert reason["reason"] == "internal_error"
    assert reason["is_retryable"] is False
