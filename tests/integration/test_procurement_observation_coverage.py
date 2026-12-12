"""Exercise notice-change comparison via real local collection and CLI readback."""
from __future__ import annotations

import json

import pytest

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.core.errors import ConfigParseError
from omnicrawler.services.application_service import ApplicationService

_FIELDS = ("procedure_id", "lot_id", "deadline", "notice_id", "previous_notice")


def _write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize("coverage", ["observations", "snapshot"])
def test_correction_feed_keeps_unseen_lot_unconfirmed(tmp_path, coverage):
    source = tmp_path / "current-notice.json"
    config = tmp_path / "task.yaml"
    raw = {
        "project": {"name": "Tender correction", "task_id": "synthetic-notice", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "crawl": {"max_depth": 0, "max_pages": 5, "concurrency": 1},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {key: {"path": key} for key in _FIELDS}},
        "updates": {"enabled": True, "revisit_completed": True, "coverage": coverage,
                    "identity_fields": ["procedure_id", "lot_id"], "ignored_fields": ["notice_id", "previous_notice"]},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }
    _write(config, raw)
    service = ApplicationService(config)

    def lot(lot_id, due, notice_id, previous=""):
        return dict(zip(_FIELDS, ("synthetic-procedure", lot_id, due, notice_id, previous), strict=True))

    baseline = [lot("LOT-0001", "2026-11-11T10:00:00Z", "N-01"),
                lot("LOT-0002", "2026-11-12T10:00:00Z", "N-01")]
    correction = [lot("LOT-0001", "2026-11-21T10:00:00Z", "N-02", "N-01"),
                  lot("LOT-0003", "2026-11-22T10:00:00Z", "N-02", "N-01")]
    _write(source, baseline)
    before = service.run()
    _write(source, correction)
    after = service.run()
    assert before["status"] == after["status"] == "succeeded"
    assert before["records"] == after["records"] == 2
    assert all(after["export"]["files"].get(kind) for kind in ("jsonl", "csv"))

    def compare(a, b):
        path = tmp_path / "comparison.json"
        main(["compare-runs", "-c", str(config), a["run_id"], b["run_id"], "-o", str(path)])
        return json.loads(path.read_text(encoding="utf-8"))

    report = compare(before, after)
    rows = {(item["after"] or item["before"])["lot_id"]: item for item in report["changes"]}
    assert set(rows) == {"LOT-0001", "LOT-0002", "LOT-0003"}
    assert rows["LOT-0001"]["change_type"] == "modified"
    assert rows["LOT-0001"]["confirmed"] and rows["LOT-0001"]["modified_fields"] == ["deadline"]
    assert rows["LOT-0001"]["before"]["notice_id"] == "N-01"
    assert rows["LOT-0001"]["after"]["previous_notice"] == "N-01"
    if coverage == "observations":
        assert rows["LOT-0002"]["change_type"] == "possibly_removed" and not rows["LOT-0002"]["confirmed"]
        assert rows["LOT-0003"]["change_type"] == "first_seen" and not rows["LOT-0003"]["confirmed"]
        assert report["removed"] == report["added"] == 0
        assert "observation_only_coverage" in report["deletion_confirmation_reasons"]
    else:
        assert rows["LOT-0002"]["change_type"] == "removed" and rows["LOT-0002"]["confirmed"]
        assert rows["LOT-0003"]["change_type"] == "added" and rows["LOT-0003"]["confirmed"]
        assert "observation_only_coverage" not in report["deletion_confirmation_reasons"]
    rerun = service.run()
    assert rerun["status"] == "succeeded" and compare(after, rerun)["changes"] == []

    raw["updates"]["coverage"] = False
    _write(config, raw)
    with pytest.raises(ConfigParseError, match=r"updates\.coverage"):
        load_config(config)
