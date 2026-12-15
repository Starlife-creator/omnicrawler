"""C-#7 / A-P2-3：``commands.run_task`` 占位符门禁、退出码与 0 记录提示直接单测。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from omnicrawler.commands import run_task


def _write_config(tmp_path: Path, *, extra: str = "") -> Path:
    path = tmp_path / "project.yaml"
    path.write_text(yaml.safe_dump({
        "project": {"name": "run-task", "workspace": str(tmp_path / "work")},
        "source": {"kind": "crawl", "seeds": ["http://127.0.0.1:1/x"]},
        "crawl": {"max_pages": 1, "max_depth": 0, "same_host": True},
        "http": {"user_agent": "RunTaskTest/1.0", "respect_robots": False, "delay_seconds": 0},
        **(yaml.safe_load(extra) if extra else {}),
    }, sort_keys=False), encoding="utf-8")
    return path


class _FakeService:
    last_kwargs: dict[str, object] = {}

    def __init__(self, _path: Path) -> None:
        pass

    def run(self, **kwargs: object) -> dict[str, object]:
        type(self).last_kwargs = kwargs
        return dict(type(self).result)

    result: dict[str, object] = {"status": "succeeded", "records": 2, "processed": 2, "errors": 0}


def test_unresolved_placeholders_scan_nested_dict_and_list() -> None:
    hits = run_task._unresolved_placeholders({
        "http": {"headers": {"X-Auth": "Bearer {{token}}"}},
        "source": {"params": [{"id": "{{id}}"}]},
        "clean": "ok",
    })
    assert len(hits) == 2
    assert any("http.headers.X-Auth" in hit for hit in hits)
    assert any("source.params[0].id" in hit for hit in hits)
    assert run_task._unresolved_placeholders({"a": "plain"}) == []


def test_zero_record_hint_blocked_only() -> None:
    hint = run_task._zero_record_hint({"frontier": {"blocked": 3}, "processed": 0, "records": 0, "errors": 0})
    assert "被安全策略或 robots 拦住" in hint
    assert "security-report" in hint


def test_zero_record_hint_processed_but_no_records() -> None:
    hint = run_task._zero_record_hint({"frontier": {}, "processed": 5, "records": 0, "errors": 0})
    assert "已成功处理 5 个页面" in hint
    assert "增量去重" in hint


def test_zero_record_hint_without_response_information_uses_neutral_text() -> None:
    hint = run_task._zero_record_hint({"frontier": {}, "processed": 0, "records": 0, "errors": 0})
    assert "摘要不足以确认响应情况" in hint
    assert "请求根本没发出去" not in hint


def test_zero_record_hint_appends_errors_tail() -> None:
    hint = run_task._zero_record_hint({"frontier": {}, "processed": 0, "records": 0, "errors": 2})
    assert "2 条错误" in hint


@pytest.mark.parametrize("archive_raw", [False, True])
def test_native_file_shape_rejection_diagnoses_recorded_response(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], archive_raw: bool,
) -> None:
    body = b'[{"total":1},null]'
    (tmp_path / "fixture.json").write_bytes(body)
    config = tmp_path / "fixture.yaml"
    config.write_text(yaml.safe_dump({
        "project": {"name": "local-rejected", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["fixture.json"]},
        "extract": {"mode": "json", "item_path": "$[1][*]",
                    "processor_options": {"collection_contract": {"object_array": True}}},
        "crawl": {"concurrency": 1, "max_depth": 0, "max_pages": 1, "max_requests": 1},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
        "incremental": {"archive_raw": archive_raw},
        "ai": {"mode": "disabled"},
        "plugins": {"paths": [], "enabled_market_plugins": []},
    }), encoding="utf-8")

    result = run_task.execute(str(config), "run")
    assert (result["exit_code"], result["status"]) == (1, "failed")
    assert (result["processed"], result["responses"], result["records"]) == (0, 1, 0)
    human = capsys.readouterr().out
    assert "已登记 1 条响应记录" in human and "没有完成页面处理" in human
    assert "请求根本没发出去" not in human and "已归档" not in human

    store = (tmp_path / "work" / "state.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(store, uri=True)) as connection:
        stored = connection.execute(
            "SELECT url, status_code, raw_path FROM responses WHERE run_id=?", (result["run_id"],)
        ).fetchall()
        assert len(stored) == 1
        url, status_code, raw_path = stored[0]
        assert url.startswith("file:") and status_code == 200  # Local transport, not HTTP.
        assert bool(raw_path) is archive_raw
        if archive_raw:
            assert Path(raw_path).read_bytes() == body
        status = connection.execute(
            "SELECT stage, retryable FROM errors WHERE run_id=?", (result["run_id"],)
        ).fetchall()
        assert status == [("extract", 0)]


def test_placeholder_gate_fails_closed_without_running_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write_config(tmp_path, extra='http: {headers: {X-Auth: "Bearer {{token}}"}}')
    called: list[object] = []
    def unexpected_service(path: Path) -> None:
        called.append(path)
        raise AssertionError("不应启动服务")

    monkeypatch.setattr(run_task, "ApplicationService", unexpected_service)

    result = run_task.execute(str(path), "run")
    assert result["status"] == "failed"
    assert result["exit_code"] == 1
    assert result["records"] == 0
    assert called == []


@pytest.mark.parametrize(
    "status,strict,records,expected_code",
    [
        ("succeeded", False, 2, 0),
        ("failed", False, 0, 1),
        ("cancelled", False, 0, 1),
        ("succeeded", True, 2, 0),
        ("succeeded", True, 0, 1),
    ],
)
def test_exit_code_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    status: str, strict: bool, records: int, expected_code: int,
) -> None:
    path = _write_config(tmp_path)
    _FakeService.result = {"status": status, "records": records, "processed": records, "errors": 0}
    monkeypatch.setattr(run_task, "ApplicationService", _FakeService)

    result = run_task.execute(str(path), "run", strict=strict)
    assert result["exit_code"] == expected_code


def test_resume_and_retry_failed_forwarded_to_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write_config(tmp_path)
    _FakeService.result = {"status": "succeeded", "records": 1, "processed": 1, "errors": 0}
    monkeypatch.setattr(run_task, "ApplicationService", _FakeService)

    run_task.execute(str(path), "resume", retry_failed=True)
    assert _FakeService.last_kwargs["resume"] is True
    assert _FakeService.last_kwargs["retry_failed"] is True


@pytest.mark.parametrize("kind,expected_warning", [
    ("confirmed", True), ("full_without_pending", False), ("failed_without_pending", False),
    ("different_run", False), ("inconsistent_pending", False), ("invalid_role_count", False),
    ("interrupted", False), ("cancelled", False), ("only_page_cut", False), ("absent_receipt", False),
])
def test_run_cli_reports_only_the_bound_submission_cut_to_people(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    kind: str, expected_warning: bool,
) -> None:
    from omnicrawler.cli import main

    path = _write_config(tmp_path)
    raw = {"maximum": 2, "submitted": 2, "by_role": {"seed": 2}, "interrupted": False, "truncated": True}
    bounds = {"frontier_pending": 1, "submission_budget": raw, "budget_exhausted": True}
    terminal = "cancelled" if kind == "cancelled" else "failed" if kind == "failed_without_pending" else "succeeded"
    records = 0 if terminal == "failed" else 2
    tail = 0 if kind in {"full_without_pending", "failed_without_pending"} else 1
    if tail == 0:
        bounds.update(frontier_pending=0, budget_exhausted=False)
        raw["truncated"] = False
    if kind == "only_page_cut":
        bounds["page_budget_exhausted"] = True
        raw["truncated"] = False
    if kind == "invalid_role_count":
        raw["by_role"] = {"seed": 3}
    if kind == "interrupted":
        raw["interrupted"] = True
    if kind == "absent_receipt":
        bounds.pop("submission_budget")
    export = {"run_id": "different" if kind == "different_run" else "current", "delivery": bounds,
              "warnings": ["PRIVATE_TEST_LOG_NOT_FOR_TTY"]}
    state = {"run_id": "current", "status": terminal, "records": records, "processed": records,
             "frontier": {"pending": 2 if kind == "inconsistent_pending" else tail}, "export": export}
    monkeypatch.setattr(_FakeService, "result", state)
    monkeypatch.setattr(run_task, "ApplicationService", _FakeService)
    expected_code = 0 if terminal == "succeeded" else 1
    args = ["run", "-c", str(path)]
    with pytest.raises(SystemExit) as normal:
        main(args)
    assert normal.value.code == expected_code
    human = capsys.readouterr()
    assert "PRIVATE_TEST_LOG_NOT_FOR_TTY" not in human.err
    assert ("crawl.max_requests" in human.err) is expected_warning
    if expected_warning:
        assert "已提交 2 次（非实际外发数），仍有 1 个 URL 待抓" in human.err
    with pytest.raises(SystemExit) as machine:
        main([*args, "--json"])
    assert machine.value.code == expected_code
    structured = capsys.readouterr()
    assert structured.err == "".join(line for line in human.err.splitlines(keepends=True)
                                     if "crawl.max_requests" not in line)
    assert json.loads(structured.out)["output"] == human.out
    assert f'"status": "{terminal}"' in human.out
