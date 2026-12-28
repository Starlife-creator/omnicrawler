from __future__ import annotations

import json

import pytest
import yaml

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.sdk.data import DatasetReader
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.current_dataset import materialize_current_dataset
from omnicrawler.services.getting_started import create_starter


def _dataset(tmp_path):
    path = create_starter(tmp_path / "dataset")
    raw = yaml.safe_load(path.read_text(encoding="utf8"))
    raw["extract"]["fields"]["region"] = {"path": "region"}
    raw["updates"] = {
        "enabled": True,
        "identity_fields": ["name", "region"],
        "revisit_completed": True,
        "notifications": {
            "enabled": True,
            "include_removed": True,
            "webhook_url": "https://example.test/hook",
        },
    }
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf8")
    return path, path.parent / "items.json"


def _write(data_file, items):
    data_file.write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf8")


def _lines(path):
    content = (path / "output" / "records.jsonl").read_bytes()
    return {json.loads(line)["data"]["name"]: line for line in content.splitlines()}


def test_current_dataset_is_live_stable_and_rebuildable_without_empty_overwrite(tmp_path):
    path, data_file = _dataset(tmp_path)
    items = [
        {"name": "苹果", "price": 10, "in_stock": True, "region": "north"},
        {"name": "香蕉", "price": 22, "in_stock": True, "region": "south"},
        {"name": "樱桃", "price": 33, "in_stock": False, "region": "east"},
    ]
    _write(data_file, items)
    assert ApplicationService(path).run()["status"] == "succeeded"
    out = tmp_path / "current"
    first = materialize_current_dataset(load_config(path), out)
    assert first["status"] == "materialized" and first["records"] == 3
    reader = DatasetReader(out)
    assert {row["data"]["name"] for row in reader.records()} == {"苹果", "香蕉", "樱桃"}
    first_lines = _lines(out)
    # Update one entity only: untouched record lines stay byte-for-byte identical.
    items[0]["price"] = 11
    _write(data_file, items)
    assert ApplicationService(path).run()["status"] == "succeeded"
    second = materialize_current_dataset(load_config(path), out)
    assert second["records"] == 3
    second_lines = _lines(out)
    second_bytes = (out / "output" / "records.jsonl").read_bytes()
    assert second_lines["香蕉"] == first_lines["香蕉"] and second_lines["樱桃"] == first_lines["樱桃"]
    assert second_lines["苹果"] != first_lines["苹果"]
    assert json.loads(second_lines["苹果"])["data"]["price"] == 11
    # Deleting the deliverable and rebuilding from persisted history reproduces the same bytes.
    import shutil
    shutil.rmtree(out)
    rebuilt = materialize_current_dataset(load_config(path), out)
    assert rebuilt["records"] == 3
    # Use the returned digest and the pre-delete bytes as the byte-level rebuild check.
    import hashlib
    assert (out / "output" / "records.jsonl").read_bytes() == second_bytes
    assert hashlib.sha256((out / "output" / "records.jsonl").read_bytes()).hexdigest() == rebuilt["records_sha256"]
    # An authoritative removal removes exactly one entity; a no-change replay keeps the current view.
    removed = [item for item in items if item["name"] != "香蕉"]
    _write(data_file, removed)
    assert ApplicationService(path).run()["status"] == "succeeded"
    after_remove = materialize_current_dataset(load_config(path), out)
    assert after_remove["records"] == 2 and after_remove["removed_entities"] == 1
    assert set(_lines(out)) == {"苹果", "樱桃"}
    before_replay = (out / "output" / "records.jsonl").read_bytes()
    assert ApplicationService(path).run()["status"] == "succeeded"
    after_replay = materialize_current_dataset(load_config(path), out)
    assert after_replay["records"] == 2
    assert (out / "output" / "records.jsonl").read_bytes() == before_replay
    assert after_replay["records_sha256"] == after_remove["records_sha256"]



def test_current_dataset_cli_returns_materialized_dataset(tmp_path, capsys):
    path, data_file = _dataset(tmp_path)
    _write(data_file, [
        {"name": "苹果", "price": 10, "in_stock": True, "region": "north"},
        {"name": "香蕉", "price": 22, "in_stock": True, "region": "south"},
    ])
    assert ApplicationService(path).run()["status"] == "succeeded"
    out = tmp_path / "cli-current"
    main(["current-dataset", "-c", str(path), "-o", str(out)])
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "materialized" and result["records"] == 2
    assert {row["data"]["name"] for row in DatasetReader(out).records()} == {"苹果", "香蕉"}


def test_current_dataset_requires_semantic_history(tmp_path):
    path = create_starter(tmp_path / "dataset")
    with pytest.raises(ValueError, match="状态库不存在"):
        materialize_current_dataset(load_config(path), tmp_path / "out")
