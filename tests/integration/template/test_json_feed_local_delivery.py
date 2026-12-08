"""JSON Feed uses the existing JSON extractor, not the RSS/Atom component."""

import csv
import json
from pathlib import Path

import pytest
import yaml

from omnicrawler.services.application_service import ApplicationService


@pytest.mark.parametrize("empty", [False, True])
def test_json_feed_preserves_ids_and_original_offsets(tmp_path: Path, empty: bool) -> None:
    items = [] if empty else [
        {"id": "A", "title": "Example", "content_text": "First", "date_published": "2026-12-07T09:00:00+01:00"},
        {"id": "B", "title": "Other", "content_text": "No date"},
    ]
    (tmp_path / "feed.json").write_text(json.dumps({
        "version": "https://jsonfeed.org/version/1.1", "title": "Fixture", "items": items,
    }), encoding="utf-8")
    cfg = {
        "project": {"name": "feed-example", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["feed.json"]},
        "extract": {"mode": "json", "item_path": "$.items[*]",
                    "fields": {"id": "$.id", "title": "$.title", "published_raw": "$.date_published"}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }
    task = tmp_path / "task.yaml"
    task.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    result = ApplicationService(task).run()
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", len(items), 0)
    files = result["export"]["files"]
    expected = [] if empty else [("A", "Example", "2026-12-07T09:00:00+01:00"), ("B", "Other", None)]
    records = [json.loads(line) for line in Path(files["jsonl"]).read_text(encoding="utf-8").splitlines()]
    assert [(r["data"]["id"], r["data"]["title"], r["data"].get("published_raw")) for r in records] == expected
    with Path(files["csv"]).open(encoding="utf-8-sig", newline="") as stream:
        assert [(r["id"], r["title"], r["published_raw"] or None) for r in csv.DictReader(stream)] == expected
