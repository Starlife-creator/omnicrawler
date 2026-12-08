"""A blocking validation must not replace the previous delivery or commit a new one."""

from __future__ import annotations

import csv
import json

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.pipeline.core import Pipeline


def test_report_only_readback_then_block_leaves_old_artifacts_intact(tmp_path):
    path = tmp_path / "task.json"
    path.write_text(json.dumps({
        "project": {"name": "delivery", "root": ".", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://fixture.invalid/"]},
        "extract": {"mode": "html", "fields": {"title": {"selector": "title"}}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
        "egress": {"enabled": False},
    }), encoding="utf-8")
    config = load_config(path)
    url = "https://fixture.invalid/"
    request = CrawlRequest(url)
    calls = []
    private_value = "SYNTHETIC-DUPLICATE-DO-NOT-EXPOSE"

    with Pipeline(config) as pipe:
        # This is the exporter's consumer contract, not an alternative plugin runtime.
        def verdict(**context):
            run_id = context["run_id"]
            calls.append(run_id)
            return {"delivery_validation": {
                "total": 205, "fatal": len(calls) > 1,
                "counts": {"missing": 1, "duplicates": 1, private_value: 12},
                "suspicious": [], "private_debug": private_value,
            }}

        pipe.registry.register_hook("before_export", verdict)
        good = pipe.state.start_run("delivery", str(path))
        assert pipe.state.save_records(good, request, [
            ExtractedRecord(url, "sample", {"key": f"id-{i}", "title": f"item-{i}"}) for i in range(205)
        ]) == 205
        result = pipe._run_exports(good)
        assert result["validation"][0]["fatal"] is False
        files = [config.workspace / "output" / filename for filename in ("records.jsonl", "records.csv")]
        previous = [file.read_bytes() for file in files]
        rows = [json.loads(line)["data"] for line in previous[0].decode().splitlines()]
        assert len(rows) == 205 and {r["title"] for r in rows} == {f"item-{i}" for i in range(205)}
        with files[1].open(encoding="utf-8-sig", newline="") as stream:
            assert {r["key"] for r in csv.DictReader(stream)} == {f"id-{i}" for i in range(205)}

        bad = pipe.state.start_run("delivery", str(path))
        pipe.state.save_records(bad, request, [ExtractedRecord(url, "sample", {"title": "not for export"})])
        with pytest.raises(ValueError, match="缺失 1，重复 1") as blocked:
            pipe._run_exports(bad)
        assert "fail_on" in str(blocked.value) and private_value not in str(blocked.value)
        assert calls == [good, bad]
        assert [file.read_bytes() for file in files] == previous
        assert pipe.state.export_commit(f"{bad}:export:default") is None
