"""Adaptive and fixed record batch widths keep identity, FTS and stored rows equivalent."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.state import StateStore


def _record(i: int, url: str) -> ExtractedRecord:
    return ExtractedRecord(
        source_url=url, record_type="item",
        data={"sku": i % 67, "text": f"marker{i % 31}", "i": i},
        evidence={"line": i},
    )


def _group_sizes(execute_calls) -> list[int]:
    sizes = []
    for call in execute_calls:
        sql = call[0]
        if " INTO records(" in sql:
            sizes.append(sql.count("?,?,?,?,?,?,?,?"))
    return sizes


@pytest.mark.parametrize("width", [1, 37, 256, "adaptive"])
@pytest.mark.parametrize("fts", [False, True])
@pytest.mark.parametrize("dedup", [(), ("sku",)])
def test_batch_widths_preserve_rows_and_fts(tmp_path: Path, width, fts: bool, dedup):
    url = "https://example.test/items"
    request = CrawlRequest(url)
    records = [_record(i, url) for i in range(300)]
    def run(configured):
        db = tmp_path / f"{width}-{fts}-{len(dedup)}-{configured}.sqlite3"
        with StateStore(db, records_fts_enabled=fts, write_batch_size=configured) as state:
            if fts and not state.fts_enabled:
                pytest.skip("SQLite build lacks FTS5/trigram")
            run_id = state.start_run("batch", "fixture")
            with pytest.MonkeyPatch.context() as mp:
                calls = []
                real_execute = state.conn.execute
                def traced(sql, *args, **kwargs):
                    calls.append((sql, *args))
                    return real_execute(sql, *args, **kwargs)
                mp.setattr(state.conn, "execute", traced)
                count = state.save_records(run_id, request, records, deduplicate_by=dedup)
            saved = state.rows("SELECT record_id,data_json,evidence_json FROM records ORDER BY record_id")
            fts_count = None
            if fts:
                fts_count = state.rows("SELECT COUNT(*) AS n FROM records_fts WHERE records_fts MATCH ?", ("marker1",))[0]["n"]
            return count, saved, _group_sizes(calls), fts_count
    count, saved, groups, fts_count = run(width)
    assert count == len(saved) == len(records)
    ref_count, ref_saved, _, ref_fts = run(1 if width != 1 else "adaptive")
    def content(rows):
        return sorted((row["data_json"], row["evidence_json"]) for row in rows)
    assert count == ref_count and content(saved) == content(ref_saved) and fts_count == ref_fts
    if isinstance(width, int):
        assert max(groups) <= width
        if width == 1:
            assert set(groups) == {1}
        elif len(saved) >= width:
            assert width in groups
    else:
        assert 1 <= min(groups) <= max(groups) <= 256 and max(groups) > 1


def test_write_batch_option_rejects_out_of_range_values(tmp_path: Path):
    with pytest.raises(ValueError):
        StateStore(tmp_path / "bad.sqlite3", write_batch_size=0)
    with pytest.raises(ValueError):
        StateStore(tmp_path / "bad.sqlite3", write_batch_size="nope")
    with StateStore(tmp_path / "ok.sqlite3", write_batch_size=37) as state:
        assert state.write_batch_size == 37


@pytest.mark.parametrize("width", [1, 37, 256, "adaptive"])
@pytest.mark.parametrize("fts", [False, True])
def test_duplicate_data_crossing_chunks_keeps_stable_identity(tmp_path: Path, width, fts: bool):
    url = "https://example.test/items"
    request = CrawlRequest(url)
    run_number = [0]
    def run(configured):
        run_number[0] += 1
        db = tmp_path / f"dup-{width}-{configured}-{run_number[0]}.sqlite3"
        with StateStore(db, records_fts_enabled=fts, write_batch_size=configured) as state:
            if fts and not state.fts_enabled:
                pytest.skip("SQLite build lacks FTS5/trigram")
            run_id = state.start_run("batch", "fixture")
            records = [
                ExtractedRecord(source_url=url, record_type="item",
                                data={"sku": i % 5}, evidence={"line": i})
                for i in range(300)
            ]
            count = state.save_records(run_id, request, records, deduplicate_by=("sku",))
            rows = state.rows("SELECT record_id,data_json,evidence_json FROM records ORDER BY record_id")
            fts_n = None
            if fts:
                fts_n = state.rows("SELECT COUNT(*) AS n FROM records_fts WHERE records_fts MATCH ?", ("5",))[0]["n"]
            return count, rows, fts_n
    count, rows, fts_n = run(width)
    ref_count, ref_rows, ref_fts = run(1)
    assert count == ref_count == 5 and len(rows) == 5
    assert sorted((r["data_json"], r["evidence_json"]) for r in rows) == sorted((r["data_json"], r["evidence_json"]) for r in ref_rows)
    assert fts_n == ref_fts


@pytest.mark.parametrize("width", [1, 37, 256, "adaptive"])
@pytest.mark.parametrize("fts", [False, True])
def test_interrupted_batch_restores_previous_rows(tmp_path: Path, width, fts: bool):
    url = "https://example.test/items"
    request = CrawlRequest(url)
    with StateStore(tmp_path / f"rollback-{width}-{fts}.sqlite3", records_fts_enabled=fts, write_batch_size=width) as state:
        if fts and not state.fts_enabled:
            pytest.skip("SQLite build lacks FTS5/trigram")
        run_id = state.start_run("batch", "fixture")
        assert state.save_records(run_id, request, [_record(0, url)]) == 1
        before = state.rows("SELECT * FROM records ORDER BY rowid")
        records = [ExtractedRecord(source_url=url, record_type="item", data={"i": i}, evidence={}) for i in range(300)]
        blocked = width - 1 if isinstance(width, int) else 64
        records[blocked].record_type = "blocked"
        state.conn.execute(
            "CREATE TRIGGER reject_blocked BEFORE INSERT ON records WHEN NEW.record_type='blocked' "
            "BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError):
            state.save_records(run_id, request, records)
        assert state.rows("SELECT * FROM records ORDER BY rowid") == before
        if fts:
            state.conn.execute("INSERT INTO records_fts(records_fts, rank) VALUES('integrity-check', 1)")


@pytest.mark.parametrize("width", [1, 37, 256, "adaptive"])
@pytest.mark.parametrize("fts", [False, True])
def test_interruption_at_multiple_commit_boundaries_then_redo(tmp_path: Path, width, fts: bool):
    url = "https://example.test/items"
    request = CrawlRequest(url)
    if width == "adaptive":
        points = [0, 63, 127, 255]
    elif width == 1:
        points = [0, 1, 299]
    else:
        points = sorted({0, width - 1, width, min(299, 2 * width - 1)})
    for blocked_at in points:
        path = tmp_path / f"redo-{width}-{fts}-{blocked_at}.sqlite3"
        with StateStore(path, records_fts_enabled=fts, write_batch_size=width) as state:
            if fts and not state.fts_enabled:
                pytest.skip("SQLite build lacks FTS5/trigram")
            run_id = state.start_run("batch", "fixture")
            old_request = CrawlRequest(url + "/old")
            assert state.save_records(run_id, old_request, [_record(0, url + "/old")]) == 1
            before = state.rows("SELECT * FROM records ORDER BY rowid")
            records = [ExtractedRecord(source_url=url, record_type="item", data={"i": i}, evidence={}) for i in range(300)]
            records[blocked_at].record_type = "blocked"
            state.conn.execute(
                "CREATE TRIGGER reject_blocked BEFORE INSERT ON records WHEN NEW.record_type='blocked' "
                "BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
            )
            with pytest.raises(sqlite3.IntegrityError):
                state.save_records(run_id, request, records)
            assert state.rows("SELECT * FROM records ORDER BY rowid") == before
            records[blocked_at].record_type = "item"
            assert state.save_records(run_id, request, records) == 300
            assert state.rows("SELECT COUNT(*) AS n FROM records WHERE run_id=?", (run_id,))[0]["n"] == 301
