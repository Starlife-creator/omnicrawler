"""S2.5.4：流式模式参数透传（进度回调与 should_stop 取消）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult


def _fetch_factory(calls: list[int]):
    def _fetch(run_id, request, *, source_deadline=None):
        calls.append(1)
        return FetchResult(
            request, request.url, 200,
            {"content-type": "text/event-stream"}, b"data: {}\n\n", 0.05,
        )
    return _fetch


def _long_poll_config(tmp_path: Path) -> Path:
    config_path = tmp_path / "task.yaml"
    config_path.write_text(
        "project: {name: s254, root: \".\", workspace: work}\n"
        "source: {kind: long_poll, seeds: [https://example.org/feed], max_messages: 5, duration_seconds: 60}\n"
        "http: {respect_robots: false, allow_private_network: true}\n",
        encoding="utf-8",
    )
    return config_path


def test_long_poll_partial_failure_keeps_collected_data(tmp_path: Path, monkeypatch) -> None:
    """S2.5.46：中途失败保留已收集消息（增量落库）。"""
    from omnicrawler.pipeline import Pipeline as PipelineCls

    calls: list[int] = []

    def _fetch(run_id, request, *, source_deadline=None):
        calls.append(1)
        if len(calls) >= 3:
            raise RuntimeError("connection dropped")
        return FetchResult(
            request, request.url, 200,
            {"content-type": "text/plain"}, b"chunk", 0.05,
        )

    with PipelineCls(load_config(_long_poll_config(tmp_path))) as pipeline:
        monkeypatch.setattr(pipeline, "_fetch_checked", _fetch)
        with pytest.raises(RuntimeError, match="connection dropped"):
            pipeline.run(callback=lambda _e, _d: None)
        rows = pipeline.state.rows("SELECT COUNT(*) AS n FROM responses")
        assert rows[0]["n"] == 2
        assert len(pipeline.state.rows("SELECT 1 FROM records")) == 2  # Two identical arrivals, not one.


def test_stream_cancel_via_should_stop(tmp_path: Path, monkeypatch) -> None:
    from omnicrawler.pipeline import Pipeline as PipelineCls

    calls: list[int] = []
    with PipelineCls(load_config(_long_poll_config(tmp_path))) as pipeline:
        monkeypatch.setattr(pipeline, "_fetch_checked", _fetch_factory(calls))
        result = pipeline.run(
            callback=lambda _e, _d: None,
            should_stop=lambda: len(calls) >= 3,
        )
    assert result["status"] == "cancelled"
    assert result["records"] == 3
    assert len(calls) >= 3


def test_stream_progress_callback_receives_events(tmp_path: Path, monkeypatch) -> None:
    from omnicrawler.pipeline import Pipeline as PipelineCls

    events: list[dict] = []

    def _on_event(event: str, details: dict) -> None:
        if event == "stream_progress":
            events.append(details)

    with PipelineCls(load_config(_long_poll_config(tmp_path))) as pipeline:
        monkeypatch.setattr(pipeline, "_fetch_checked", _fetch_factory([]))
        result = pipeline.run(max_pages=3, callback=_on_event)
    assert result["status"] == "partial_success"
    assert [item["processed"] for item in events] == [1, 2, 3]
    assert all(isinstance(item["messages"], int) for item in events)
    assert all(item["limit"] == 3 for item in events)


@pytest.mark.parametrize("kind", ["long_poll", "websocket", "sse"])
def test_stream_events_have_distinct_local_and_mirror_ids(tmp_path, monkeypatch, kind):
    from omnicrawler.pipeline import Pipeline
    from omnicrawler.services import record_sinks

    cfg = load_config(_long_poll_config(tmp_path))
    url = ("wss" if kind == "websocket" else "https") + "://127.0.0.1:1/feed"
    headers = {"X-Fixture": "stream-source"}
    cfg.raw["source"].update(kind=kind, seeds=[url], max_messages=2, headers=headers)
    cfg.raw["extract"].update(mode="json", item_path="$" if kind == "sse" else "$.rows[*]")
    messages: list[dict[str, Any]]
    if kind == "sse":
        # collect_sse returns string fields, not a nested JSON array.
        messages = [{"id": "1", "data": "A"}, {"id": "2", "data": "B"}]
        expected = messages
    else:
        messages = [{"rows": [{"v": f"{key}1"}, {"v": f"{key}2"}]} for key in ("A", "B")]
        expected = [row for m in messages for row in m["rows"]]

    incoming = iter(messages)

    def poll(_run, request, *, source_deadline=None):
        return FetchResult(request, url, 200, {"content-type": "application/json"}, json.dumps(next(incoming)).encode(), 0)

    def collect(*_args, **_kwargs):
        return [ExtractedRecord(url, kind, data) for data in messages]

    pg, search = MagicMock(), MagicMock()
    monkeypatch.setattr(record_sinks, "_opensearch_helpers", lambda: None)
    monkeypatch.setattr("omnicrawler.pipeline._run.collect_sse", collect)
    monkeypatch.setattr("omnicrawler.pipeline._run.collect_websocket", collect)
    progress = []
    with Pipeline(cfg) as pipeline:
        monkeypatch.setattr(pipeline, "_fetch_checked", poll)
        pipeline.record_sinks.sinks.extend([
            ("pg", record_sinks.PostgreSQLRecordSink("", connection=pg)),
            ("search", record_sinks.OpenSearchRecordSink([], client=search)),
        ])
        result = pipeline.run(callback=lambda e, info: progress.append(info["messages"]) if e == "stream_progress" else None)
        stored = pipeline.state.rows("SELECT request_fingerprint, data_json FROM records ORDER BY rowid")
    assert progress == [len(expected) // 2, len(expected)]
    cursor = pg.cursor.return_value.__enter__.return_value
    parameters = [row for call in cursor.executemany.call_args_list for row in call.args[1]]
    documents = [call.kwargs for call in search.index.call_args_list]
    assert [json.loads(row[5]) for row in parameters] == [doc["body"]["data"] for doc in documents] == expected
    assert [row[0] for row in parameters] == [doc["id"] for doc in documents]
    fp = CrawlRequest(url, headers=headers).fingerprint
    assert {row["request_fingerprint"] for row in stored} == {row[2] for row in parameters} == {fp}
    assert {doc["body"]["request_fingerprint"] for doc in documents} == {fp}
    assert len({row[0] for row in parameters}) == result["records"] == len(expected)
    assert [json.loads(row["data_json"]) for row in stored] == expected


@pytest.mark.parametrize("failure", ["save", "outer"])
def test_stream_cursor_and_records_rollback_together(tmp_path, monkeypatch, failure):
    from omnicrawler.pipeline.record_ingress import accept_stream_records
    from omnicrawler.state import StateStore

    db = tmp_path / "stream.sqlite3"
    request = CrawlRequest("https://example.invalid/feed")
    items = [ExtractedRecord(request.url, "item", {"v": "unchanged"})]
    with StateStore(db) as state:
        run = state.start_run("events", "fixture")
        save_checkpoint = state.save_checkpoint

        def reject_after_write(*args, **kwargs):
            save_checkpoint(*args, **kwargs)
            assert state.conn.in_transaction
            raise RuntimeError("injected")

        with pytest.raises(RuntimeError, match="injected"):
            if failure == "save":
                with monkeypatch.context() as m:
                    m.setattr(state, "save_checkpoint", reject_after_write)
                    accept_stream_records(state, run, request, items)
            else:
                with state.record_stage_transaction():
                    accept_stream_records(state, run, request, items)
                    assert state.conn.in_transaction
                    raise RuntimeError("injected")
        assert not state.rows("SELECT 1 FROM records")
        assert state.checkpoint(run, "stream_event", request.fingerprint) is None
        count, first = accept_stream_records(state, run, request, items)
        assert (count, first.event_number) == (1, 1)

    with StateStore(db) as state:
        # Re-open the store and reconstruct the original request, no in-memory counters.
        count, second = accept_stream_records(state, run, CrawlRequest(request.url), items)
        assert (count, second.event_number) == (1, 2)
        assert state.save_records(run, second, items) == 1  # REPLACE counts one, not a new message.
        assert len(state.rows("SELECT 1 FROM records")) == 2


def test_stream_identity_is_host_only_and_does_not_replace_stable_keys():
    from omnicrawler.core.models import StreamRecordRequest
    from omnicrawler.core.record_storage_identity import storage_identity

    request = CrawlRequest("https://example.invalid/feed", meta={"event_number": 2})
    first = StreamRecordRequest(request.url, event_number=1)
    second = StreamRecordRequest(request.url, event_number=2)
    row = ExtractedRecord(request.url, "one", {"id": 1})
    other = ExtractedRecord(request.url, "two", {"id": 1})
    assert request.fingerprint == first.fingerprint == second.fingerprint
    assert len({storage_identity("run", req, item, index)[0] for req, item, index in (
        (request, row, 1), (first, row, 1), (second, row, 1), (first, row, 2), (first, other, 1),
    )}) == 5
    assert storage_identity("run", first, row, 1, ("id",)) == storage_identity("run", request, row, 1, ("id",))


@pytest.mark.parametrize("failure", ["local", "strict", "permissive"])
def test_stream_mirror_observes_only_committed_events_and_does_not_retry(tmp_path, monkeypatch, failure):
    from omnicrawler.pipeline import Pipeline

    cfg = load_config(_long_poll_config(tmp_path))
    cfg.raw["source"]["max_messages"] = 2
    delivered = []
    with Pipeline(cfg) as pipe:
        state = pipe.state
        original = state.save_checkpoint

        def save(run, stage, key, payload, **kwargs):
            original(run, stage, key, payload, **kwargs)
            if failure == "local" and stage == "stream_event" and payload["event_number"] == 2:
                raise RuntimeError("local")

        def mirror(run, event, rows):
            assert not state.conn.in_transaction
            saved = state.checkpoint(run, "stream_event", event.fingerprint)
            assert saved is not None
            delivered.append((event.event_number, saved["payload"]["event_number"], len(rows)))
            if event.event_number == 2:
                raise RuntimeError(failure)

        monkeypatch.setattr(state, "save_checkpoint", save)
        monkeypatch.setattr(pipe, "_fetch_checked", _fetch_factory([]))
        sink = MagicMock()
        sink.write.side_effect = mirror
        pipe.record_sinks.sinks.append(("mirror", sink))
        pipe.record_sinks.fail_open = failure == "permissive"
        if failure == "permissive":
            assert pipe.run()["status"] == "succeeded"
        else:
            with pytest.raises(RuntimeError, match=failure):
                pipe.run()
        expected = [(1, 1, 1)] if failure == "local" else [(1, 1, 1), (2, 2, 1)]
        assert delivered == expected
        assert len(state.rows("SELECT 1 FROM records")) == len(expected)
        assert len(pipe.record_sinks.errors) == int(failure != "local")


def test_invalid_stream_cursor_is_not_treated_as_an_empty_history(tmp_path):
    from omnicrawler.pipeline.record_ingress import accept_stream_records
    from omnicrawler.state import StateStore

    req = CrawlRequest("https://example.invalid/feed")
    with StateStore(tmp_path / "cursor.sqlite3") as state:
        run = state.start_run("events", "fixture")
        state.save_checkpoint(run, "stream_event", req.fingerprint, {"event_number": False})
        with pytest.raises(ValueError, match="消息序号"):
            accept_stream_records(state, run, req, [ExtractedRecord(req.url, "event", {"v": "new"})])
        assert not state.rows("SELECT 1 FROM records")


@pytest.mark.parametrize("kind", ["long_poll", "sse", "websocket"])
@pytest.mark.parametrize(("pages", "messages", "seconds"), [(0, 2, 5), (2, 0, 5), (2, 2, 0)])
def test_stream_zero_never_admits_a_seed(tmp_path, monkeypatch, kind, pages, messages, seconds):
    from omnicrawler.pipeline import Pipeline

    cfg = load_config(_long_poll_config(tmp_path))
    cfg.raw["source"].update(kind=kind, max_messages=messages, duration_seconds=seconds)
    with Pipeline(cfg) as pipe:
        monkeypatch.setattr(pipe.source, "seed", lambda: pytest.fail("zero allowance reached source"))
        with pytest.raises(ValueError, match="事件预算|max_messages|duration_seconds"):
            pipe.run(max_pages=pages)


@pytest.mark.parametrize("kind", ["long_poll", "sse", "websocket"])
@pytest.mark.parametrize(("override", "configured", "messages"), [(1, 10, 3), (5, 10, 1), (None, 1, 3)])
def test_stream_budget_shared_across_seeds(tmp_path, monkeypatch, kind, override, configured, messages):
    from omnicrawler.pipeline import Pipeline

    cfg = load_config(_long_poll_config(tmp_path))
    prefix = "wss" if kind == "websocket" else "https"
    cfg.raw["source"].update(kind=kind, max_messages=messages, seeds=[
        f"{prefix}://127.0.0.1:1/first", f"{prefix}://127.0.0.1:1/second",
    ])
    cfg.raw["crawl"]["max_pages"] = configured
    calls = []

    def collect(_config, request, *, max_messages, **_kwargs):
        assert max_messages == 1
        calls.append(1)
        return [ExtractedRecord(request.url, kind, {"value": "ok"})]

    with Pipeline(cfg) as pipe:
        monkeypatch.setattr(pipe, "_fetch_checked", _fetch_factory(calls))
        monkeypatch.setattr("omnicrawler.pipeline._run.collect_sse", collect)
        monkeypatch.setattr("omnicrawler.pipeline._run.collect_websocket", collect)
        result = pipe.run(max_pages=override)
    assert calls == [1]
    assert result["processed"] == 1 and result["status"] == "partial_success"
    assert result["export"]["delivery"]["stream_coverage"] == "bounded_observation"
    assert result["export"]["delivery"]["budget_exhausted"] is True


def test_stream_override_caps_events_not_rows_and_preserves_numeric_strings(tmp_path, monkeypatch):
    from omnicrawler.pipeline import Pipeline

    cfg = load_config(_long_poll_config(tmp_path))
    cfg.raw["crawl"]["max_pages"] = 1
    cfg.raw["source"].update(max_messages="4", duration_seconds="30")
    cfg.raw["extract"].update(mode="json", item_path="$.rows[*]")

    def poll(_run, request, *, source_deadline=None):
        return FetchResult(request, request.url, 200, {"content-type": "application/json"},
                           b'{"rows":[{"v":1},{"v":2}]}', 0)

    with Pipeline(cfg) as pipe:
        monkeypatch.setattr(pipe, "_fetch_checked", poll)
        result = pipe.run(max_pages=3)
    assert result["processed"] == 3 and result["records"] == 6
    assert result["stream_budget"]["maximum_events"] == result["stream_budget"]["processed_events"] == 3
    assert result["status"] == "partial_success"


@pytest.mark.parametrize("confirmed", [True, False])
def test_stream_stop_during_fetch_requires_confirmed_control(tmp_path, monkeypatch, confirmed):
    from omnicrawler.core.errors import TaskStoppedError
    from omnicrawler.pipeline import Pipeline

    with Pipeline(load_config(_long_poll_config(tmp_path))) as pipe:
        def stop(_run, _request, *, source_deadline=None):
            if confirmed:
                pipe.run_control.request_stop()
            raise TaskStoppedError("refused")

        monkeypatch.setattr(pipe, "_fetch_checked", stop)
        if confirmed:
            result = pipe.run()
            assert result["status"] == "cancelled" and result["processed"] == 0
            assert result["export"]["delivery_outcome"]["status"] == "not_published"
        else:
            with pytest.raises(TaskStoppedError):
                pipe.run()


def test_stream_single_window_is_not_a_removal_baseline(tmp_path, monkeypatch):
    from omnicrawler.pipeline import Pipeline

    cfg = load_config(_long_poll_config(tmp_path))
    cfg.raw["updates"].setdefault("notifications", {})["include_removed"] = True
    with Pipeline(cfg) as pipe:
        monkeypatch.setattr(pipe, "_fetch_checked", _fetch_factory([]))
        monkeypatch.setattr("omnicrawler.services.record_deletions.finalize_removed",
                            lambda *_a, **_k: pytest.fail("stream cannot prove deletion"))
        result = pipe.run()
    assert result["status"] == "succeeded"
    assert result["stream_budget"]["source_coverage"] == "bounded_observation"
    assert result["export"]["delivery"]["stream_event_limit"] == result["processed"] == 5
