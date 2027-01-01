"""Local watermarked live-table contract: pages, versions, selections and rollback."""
from __future__ import annotations

import hashlib
import tracemalloc

import pytest

from omnicrawler.services.revision_table import LiveTable


def _rows():
    return [{"entity": "a", "fields": {"group": "x", "score": 10, "label": "old-a"}},
            {"entity": "b", "fields": {"group": "x", "score": 30, "label": "old-b"}},
            {"entity": "c", "fields": {"group": "y", "score": 20, "label": "old-c"}}]


def test_watermark_history_freeze_late_duplicate_and_conflict(tmp_path):
    table = LiveTable(tmp_path / "live.sqlite3")
    initial = table.init(_rows())
    first = table.query(sort="score", descending=True, page_size=2)
    assert first["total"] == 3 and [row["entity"] for row in first["rows"]] == ["b", "c"]
    assert first["rows"][0]["fields"]["label"] == "old-b"
    assert table.query(filters={"group": "x"})["total"] == 2
    frozen = table.freeze(ids=["a", "b"], as_of=1)
    assert frozen["rows"][0]["fields"]["label"] == "old-a"
    changed = table.apply([{"entity": "a", "version": 2, "fields": {"group": "x", "score": 99, "label": "new-a"}}])
    assert changed["watermark"] == 2 and changed["applied"] == 1
    assert table.query(as_of=1, sort="score", descending=True)["rows"][0]["fields"]["label"] == "old-b"
    assert table.query(sort="score", descending=True)["rows"][0]["fields"]["label"] == "new-a"
    assert table.resolve(frozen["token"])["rows"][0]["fields"]["label"] == "old-a"
    stale = table.apply([{"entity": "a", "version": 1, "fields": {"group": "x", "score": 1, "label": "stale"}}])
    assert stale["applied"] == 0 and stale["stale"] == 1
    before = table.digest()
    late = table.apply([{"entity": "a", "version": 3, "fields": {"group": "x", "score": 1, "label": "late"}}], watermark=1)
    assert late["late_watermark"] is True and table.digest() == before
    assert table.history("a")[-1]["fields"]["label"] == "new-a"
    assert len(table.history("a")) == 2
    duplicate = table.apply([{"entity": "a", "version": 2, "fields": {"group": "x", "score": 99, "label": "new-a"}}])
    assert duplicate["applied"] == 0 and duplicate["duplicates"] == 1
    with pytest.raises(ValueError, match="冲突值"):
        table.apply([{"entity": "a", "version": 2, "fields": {"group": "x", "score": 1, "label": "conflict"}}])
    assert table.digest() == before and initial["rows"] == 3


def test_cancel_and_generator_failure_roll_back_whole_batch(tmp_path):
    table = LiveTable(tmp_path / "live.sqlite3")
    table.init(_rows())
    before, at = table.digest(), table.query()["watermark"]
    calls = []
    def cancel():
        calls.append(1)
        return len(calls) > 1
    with pytest.raises(InterruptedError):
        table.apply(({"entity": f"x{i}", "version": 1, "fields": {"score": i}} for i in range(300)), cancel=cancel)
    assert table.digest() == before and table.query()["watermark"] == at
    def broken():
        yield {"entity": "y1", "version": 1, "fields": {"score": 1}}
        raise OSError("disconnect between rows")
    with pytest.raises(OSError):
        table.apply(broken())
    assert table.digest() == before and table.query()["total"] == 3


def test_100k_paging_sort_filter_history_and_bounded_view_memory(tmp_path):
    table = LiveTable(tmp_path / "live.sqlite3")
    rows = ({"entity": f"e-{i:06d}", "fields": {"group": f"g{i % 10}", "score": (i * 37) % 100000}} for i in range(100000))
    table.init(rows)
    tracemalloc.start()
    page = table.query(sort="score", descending=True, page=200, page_size=100)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert page["total"] == 100000 and page["pages"] == 1000 and len(page["rows"]) == 100
    scores = [row["fields"]["score"] for row in page["rows"]]
    assert scores == sorted(scores, reverse=True)
    first_score = table.query(sort="score", descending=True, page_size=1)["rows"][0]["fields"]["score"]
    assert first_score == 99999
    grouped = table.query(filters={"group": "g3"}, page_size=1)
    assert grouped["total"] == 10000
    assert peak < 8 * 1024 * 1024, f"paging allocated {peak} bytes"
    table.apply([{"entity": "e-000001", "version": 2, "fields": {"group": "g3", "score": 100001}}])
    assert table.query(as_of=1, filters={"group": "g3"}, sort="score", descending=True, page_size=1)["total"] == 10000
    assert table.query(filters={"group": "g3"}, sort="score", descending=True, page_size=1)["rows"][0]["fields"]["score"] == 100001
    diff = table.diff(1, 2)
    assert diff["affected_ids"] == ["e-000001"] and diff["changed_count"] == 1


def test_diff_and_bound_preview_apply_reject_stale(tmp_path):
    table = LiveTable(tmp_path / "live.sqlite3")
    table.init(_rows())
    table.apply([{"entity": "a", "version": 2, "fields": {"group": "x", "score": 20, "label": "new-a"}}])
    diff = table.diff(1, 2)
    assert diff["affected_ids"] == ["a"] and diff["changed_count"] == 1
    assert diff["changed"][0]["fields"]["score"] == {"before": 10, "after": 20}
    bind = {"rule_sha256": hashlib.sha256(b"rule").hexdigest(),
            "input_sha256": hashlib.sha256(b"input").hexdigest(),
            "scope_sha256": hashlib.sha256(b"scope").hexdigest(),
            "lock_sha256": hashlib.sha256(b"lock").hexdigest()}
    before = table.digest()
    preview = table.preview(2, {"b": {"group": "x", "score": 99, "label": "preview-b"},
                                  "c": {"group": "y", "score": 20, "label": "old-c"}}, **bind)
    assert preview["affected_ids"] == ["b"] and preview["changed_count"] == 1
    assert preview["applied"] is False and table.digest() == before
    assert table.query(filters={"label": "preview-b"})["total"] == 0
    with pytest.raises(ValueError, match="失效"):
        table.apply_preview(preview["preview_token"], **{**bind, "rule_sha256": hashlib.sha256(b"other").hexdigest()})
    with pytest.raises(ValueError, match="失效"):
        table.apply_preview(preview["preview_token"], **{**bind, "lock_sha256": hashlib.sha256(b"other").hexdigest()})
    applied = table.apply_preview(preview["preview_token"], **bind)
    assert applied["applied"] == 1 and applied["watermark"] == 3
    assert table.query(filters={"label": "preview-b"})["total"] == 1
    stale = table.preview(3, {"c": {"group": "y", "score": 77, "label": "preview-c"}}, **bind)
    table.apply([{"entity": "b", "version": 3, "fields": {"group": "x", "score": 5, "label": "unrelated"}}])
    with pytest.raises(ValueError, match="失效"):
        table.apply_preview(stale["preview_token"], **bind)


def test_preview_apply_cancel_rolls_back(tmp_path):
    table = LiveTable(tmp_path / "live.sqlite3")
    table.init(_rows())
    bind = {"rule_sha256": "a" * 64, "input_sha256": "b" * 64, "scope_sha256": "c" * 64, "lock_sha256": "d" * 64}
    preview = table.preview(1, {"a": {"group": "x", "score": 77, "label": "cancel-a"}}, **bind)
    before = table.digest()
    with pytest.raises(InterruptedError):
        table.apply_preview(preview["preview_token"], **bind, cancel=lambda: True)
    assert table.digest() == before and table.query()["watermark"] == 1



def test_apply_preview_rejects_manual_edit_inserted_before_write_lock(tmp_path):
    import inspect
    import sys

    path = tmp_path / "live.sqlite3"
    table = LiveTable(path)
    table.init({"A": {"bucket": "X"}, "B": {"bucket": "Y"}}, watermark=1)
    table.apply([{"entity": "A", "version": 2, "fields": {"bucket": "Y"}},
                 {"entity": "B", "version": 2, "fields": {"bucket": "X"}}], watermark=2)
    bind = {"rule_sha256": "a" * 64, "input_sha256": "b" * 64,
            "scope_sha256": "c" * 64, "lock_sha256": "d" * 64}
    preview = table.preview(2, {"A": {"bucket": "patch"}}, **bind)
    lines, start = inspect.getsourcelines(LiveTable.apply_preview)
    stop = start + next(i for i, line in enumerate(lines) if 'planned = payload.get("changes")' in line)
    injected: list[int] = []

    def inject(frame, event, arg):
        if (event == "line" and frame.f_code is LiveTable.apply_preview.__code__
                and frame.f_lineno == stop and not injected):
            injected.append(1)
            LiveTable(path).apply([{"entity": "A", "version": 3, "fields": {"bucket": "manual"}}], watermark=3)
        return inject

    sys.settrace(inject)
    try:
        with pytest.raises(ValueError, match="旧预览已失效"):
            table.apply_preview(preview["preview_token"], **bind)
    finally:
        sys.settrace(None)
    assert injected
    history = table.history("A")
    assert len(history) == 3 and history[-1]["fields"] == {"bucket": "manual"}
    assert table.query()["watermark"] == 3
