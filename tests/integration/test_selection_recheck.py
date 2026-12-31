from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from omnicrawler.core.config import AppConfig, load_config
from omnicrawler.services import run_revision_preview as module
from omnicrawler.services.getting_started import create_starter
from omnicrawler.services.revision_table import LiveTable
from omnicrawler.services.run_revision_preview import recheck_selected_rows


def _config(tmp_path: Path) -> AppConfig:
    return load_config(create_starter(tmp_path))


def _table(tmp_path: Path) -> LiveTable:
    table = LiveTable(tmp_path / "live.sqlite3")
    table.init([
        {"entity": "e-0", "fields": {"title": "A"}}, {"entity": "e-1", "fields": {"title": "B"}},
        {"entity": "e-2", "fields": {"title": "C"}}, {"entity": "e-3", "fields": {"score": 3}},
        {"entity": "e-4", "fields": {"title": "E"}},
    ])
    return table


def _fake(values: dict[str, str], errors: dict[str, str] | None = None):
    responses: list[dict[str, Any]] = []

    def fake(config, gaps, *, approved, extract, cancel, egress):
        responses.append({"gaps": dict(gaps), "approved": sorted(approved)})
        return {"status": "failed" if errors else "complete", "complete": not errors,
                "page_requests": len(gaps), "values": {key: {"value": value, "status": 200}
                                                for key, value in values.items() if key in gaps},
                "errors": errors or {}}

    return fake, responses


def test_recheck_reports_changes_and_without_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    table = _table(tmp_path)
    selection = table.freeze(ids=[f"e-{i}" for i in range(5)])
    sources = {f"e-{i}": f"https://example.test/{i}" for i in range(4)}
    fake, calls = _fake({"e-0": "A", "e-1": "B2", "e-2": "C", "e-3": "D"})
    monkeypatch.setattr(module, "fetch_approved_gap_evidence", fake)
    before = table.digest()
    result = recheck_selected_rows(
        table, selection["token"], field="title", sources=sources, approved=[f"e-{i}" for i in range(5)],
        config=config, extract=lambda page: "x", egress=object(),
    )
    assert result["page_requests"] == 4 and result["fetched_count"] == 4
    assert calls == [{"gaps": sources, "approved": "e-0,e-1,e-2,e-3".split(",")}]
    assert result["unchanged"] == ["e-0", "e-2"]
    assert result["changed"] == [{"entity": "e-1", "before": "B", "after": "B2"}]
    assert result["missing_old"] == ["e-3"] and result["without_source"] == ["e-4"]
    assert result["failed"] == [] and result["complete"] is False
    assert result["applied"] is False and result["production_unchanged"] is True
    assert table.digest() == before and table.resolve(selection["token"])["ids"] == selection["ids"]


def test_recheck_failure_is_not_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    table = _table(tmp_path)
    selection = table.freeze(ids=["e-0", "e-1"])
    sources = {"e-0": "https://example.test/0", "e-1": "https://example.test/1"}
    fake, _ = _fake({"e-0": "A"}, {"e-1": "PermissionError"})
    monkeypatch.setattr(module, "fetch_approved_gap_evidence", fake)
    result = recheck_selected_rows(
        table, selection["token"], field="title", sources=sources, approved=list(sources),
        config=config, extract=lambda page: "x", egress=object(),
    )
    assert result["status"] == "selection_recheck_partial" and result["complete"] is False
    assert result["unchanged"] == ["e-0"] and result["failed"] == ["e-1"]
    assert result["changed"] == [] and result["production_unchanged"] is True


def test_recheck_rejects_items_outside_frozen_selection(tmp_path: Path) -> None:
    table = _table(tmp_path)
    selection = table.freeze(ids=["e-0"])
    with pytest.raises(ValueError, match="冻结选区"):
        recheck_selected_rows(
            table, selection["token"], field="title", sources={"e-1": "https://example.test/1"},
            approved=["e-1"], config=None, extract=lambda page: "x", egress=object(),  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="批准"):
        recheck_selected_rows(
            table, selection["token"], field="title", sources={}, approved=[],
            config=None, extract=lambda page: "x", egress=object(),  # type: ignore[arg-type]
        )
