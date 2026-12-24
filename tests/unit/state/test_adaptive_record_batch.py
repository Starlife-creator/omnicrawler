"""Adaptive and fixed record batch widths keep identity, FTS and stored rows equivalent."""
from __future__ import annotations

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
