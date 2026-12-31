from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnicrawler.core.config import AppConfig, load_config
from omnicrawler.services import run_revision_preview as module
from omnicrawler.services.getting_started import create_starter
from omnicrawler.services.run_revision_preview import fetch_approved_gap_evidence


def _config(tmp_path: Path) -> AppConfig:
    return load_config(create_starter(tmp_path))


def test_fetch_approved_unfetched_gaps_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    fetched: list[str] = []

    def fake(url: str, *, config: Any, egress: Any) -> SimpleNamespace:
        fetched.append(url)
        return SimpleNamespace(status=200, body=url.rsplit("/", 1)[-1].encode())

    monkeypatch.setattr(module, "fetch_static_page", fake)
    gaps = {f"e-{i}": f"https://example.test/item-{i}" for i in range(30)}
    approved = [f"e-{i}" for i in range(20)]
    existing = {f"e-{i}": "already" for i in range(3)} | {"e-029": "unapproved"}
    result = fetch_approved_gap_evidence(
        config, gaps, approved=approved, extract=lambda page: page.body.decode(),
        existing=existing, egress=object(),
    )
    assert result["status"] == "complete" and result["complete"] is True
    assert result["already_have"] == ["e-0", "e-1", "e-2"]
    assert result["skipped_unapproved"] == [f"e-{i}" for i in range(20, 30)]
    assert result["page_requests"] == len(result["values"]) == 17
    assert result["values"]["e-3"] == {"value": "item-3", "status": 200}
    assert len(fetched) == 17 and all("/item-" in url for url in fetched)
    assert not any(url.endswith("/item-29") for url in fetched)
    assert not any(url.endswith(tuple(f"/item-{i}" for i in range(3))) for url in fetched)


def test_fetch_cancels_before_next_gap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    fetched: list[str] = []

    def fake(url: str, *, config: Any, egress: Any) -> SimpleNamespace:
        fetched.append(url)
        return SimpleNamespace(status=200, body=b"value")

    monkeypatch.setattr(module, "fetch_static_page", fake)
    state = {"calls": 0}

    def cancel() -> bool:
        state["calls"] += 1
        return state["calls"] > 1

    gaps = {f"e-{i}": f"https://example.test/item-{i}" for i in range(5)}
    result = fetch_approved_gap_evidence(
        config, gaps, approved=list(gaps), extract=lambda page: page.body.decode(),
        cancel=cancel, egress=object(),
    )
    assert result["status"] == "cancelled" and result["complete"] is False
    assert result["page_requests"] == 1 and len(fetched) == 1 and len(result["values"]) == 1


def test_fetch_stops_on_failure_without_using_later_gaps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    fetched: list[str] = []

    def fake(url: str, *, config: Any, egress: Any) -> SimpleNamespace:
        fetched.append(url)
        if url.endswith("/fail"):
            raise PermissionError("robots")
        return SimpleNamespace(status=200, body=b"value")

    monkeypatch.setattr(module, "fetch_static_page", fake)
    gaps = {"a": "https://example.test/ok", "b": "https://example.test/fail", "c": "https://example.test/later"}
    result = fetch_approved_gap_evidence(
        config, gaps, approved=list(gaps), extract=lambda page: page.body.decode(), egress=object(),
    )
    assert result["status"] == "failed" and result["complete"] is False
    assert result["page_requests"] == 2 and len(fetched) == 2
    assert "a" in result["values"] and result["errors"] == {"b": {"error_type": "PermissionError"}}
    assert "c" not in result["values"]


def test_fetch_rejects_invalid_approval(tmp_path: Path) -> None:
    config = _config(tmp_path)
    gaps = {"a": "https://example.test/a"}
    with pytest.raises(ValueError, match="批准"):
        fetch_approved_gap_evidence(config, gaps, approved=[], extract=lambda page: "x", egress=object())
    with pytest.raises(ValueError, match="来自"):
        fetch_approved_gap_evidence(config, gaps, approved=["elsewhere"], extract=lambda page: "x", egress=object())
