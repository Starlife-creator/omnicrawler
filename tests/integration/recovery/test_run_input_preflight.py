"""Invalid fresh-run limits must be refused before configured sinks are opened."""
from __future__ import annotations

import csv
import json
import socket

import pytest

from omnicrawler.pipeline_ops.run_limits import stream_limits
from omnicrawler.services import record_sinks
from omnicrawler.services.application_service import ApplicationService


def _task(tmp_path, monkeypatch, source):
    inputs = tmp_path / "input.json"
    inputs.write_text('[{"item":"owned"}]', encoding="utf-8")
    work = tmp_path / "work"
    config = tmp_path / "task.json"
    config.write_text(json.dumps({
        "project": {"name": "preflight", "workspace": "work", "task_id": "preflight"},
        "source": source,
        "extract": {"mode": "json", "item_path": "$[*]"},
        "crawl": {"max_pages": 1, "concurrency": 1},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
        "plugins": {"paths": [], "enabled_market_plugins": []},
        "storage": {"records": {"backends": [{"kind": "postgresql", "dsn": "inert fixture"}]}},
    }), encoding="utf-8")
    actions = []

    class InertRecordSink:
        def __init__(self, *_args, **_kwargs):
            actions.append("init")

        def write(self, _run_id, _request, records):
            actions.append(f"write:{len(records)}")
            return len(records)

        def close(self):
            actions.append("close")

    def no_network(*_args, **_kwargs):
        pytest.fail("the inert preflight test must not open a network connection")

    monkeypatch.setattr(record_sinks, "PostgreSQLRecordSink", InertRecordSink)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    return config, work, actions


@pytest.mark.parametrize(("source_kind", "pages", "settings", "message"), [
    ("file", -1, {}, "max_pages"),
    ("file", False, {}, "max_pages"),
    ("sse", 0, {}, "budget-zero"),
    ("long_poll", 0, {}, "budget-zero"),
    ("websocket", 0, {}, "budget-zero"),
    ("sse", 1, {"max_messages": 0}, "source.max_messages"),
    ("sse", 1, {"duration_seconds": "inf"}, "source.duration_seconds"),
])
def test_rejected_public_budget_never_constructs_configured_sink(tmp_path, monkeypatch, source_kind, pages,
                                                                  settings, message):
    if source_kind == "file":
        source = {"kind": source_kind, "local_files": ["input.json"]}
    else:
        scheme = "ws" if source_kind == "websocket" else "http"
        source = {"kind": source_kind, "seeds": [f"{scheme}://127.0.0.1:61999/unused"], **settings}
    config, work, actions = _task(tmp_path, monkeypatch, source)
    events = []
    with pytest.raises(ValueError, match=message if message != "budget-zero" else "\u4e8b\u4ef6\u9884\u7b97\u4e3a\u96f6"):
        ApplicationService(config, event_sink=events.append).run(max_pages=pages)
    assert actions == []
    assert not (work / "state.sqlite3").exists()
    assert [event["name"] for event in events if event["category"] == "stage"] == ["run_started", "run_finished"]


@pytest.mark.parametrize("pages", [None, 0, 1])
def test_ordinary_zero_or_valid_pages_retains_existing_native_delivery(tmp_path, monkeypatch, pages):
    config, work, actions = _task(tmp_path, monkeypatch, {"kind": "file", "local_files": ["input.json"]})
    result = ApplicationService(config).run(max_pages=pages)
    delivered = 0 if pages == 0 else 1
    assert result["status"] == "succeeded" and result["records"] == delivered
    assert actions[0] == "init" and actions[-1] == "close"
    assert actions.count("init") == 1
    assert actions.count("write:1") == delivered
    with (work / "output" / "records.csv").open(encoding="utf-8-sig", newline="") as file:
        assert len(list(csv.DictReader(file))) == delivered
    assert len((work / "output" / "records.jsonl").read_text("utf-8").splitlines()) == delivered


def test_stream_limits_keep_legacy_digit_and_decimal_strings():
    assert stream_limits({"max_messages": "2", "duration_seconds": "1.25"}) == (2, 1.25)
