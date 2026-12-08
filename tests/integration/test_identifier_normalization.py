"""Local source observations: identifier spelling is not a numeric-format hint."""
import json
from pathlib import Path

import pytest
import yaml

from omnicrawler.core.models import ExtractedRecord
from omnicrawler.quality.normalizers import NormalizePolicy, normalize_records
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore


@pytest.mark.parametrize("key", ["id", "ID", "SKU", "uuid", "doi", "编号", "货号", "custom.business.key"])
@pytest.mark.parametrize("value", ["1E3", "+17", "Ａ－００７"])
def test_declared_and_conventional_identifier_spelling_is_preserved(key, value):
    row = ExtractedRecord("fixture", "product", {key: value})
    normalize_records([row], fields={key: {"type": "text"}}, identity_fields=("custom.business.key",))
    assert row.data == {key: value}
    assert "_normalization" not in row.evidence


def test_only_explicit_conversion_changes_an_identifier_and_is_evidenced():
    row = ExtractedRecord("fixture", "product", {"sku": "1E3", "id": "+17", "identifier": "Ａ－００７",
                                                  "liquidity": "1E3", "sku_price": "1.50"})
    normalize_records([row], policy=NormalizePolicy(types={"sku": "float", "id": "integer", "identifier": "text"}))
    assert row.data == {"sku": "1000", "id": "17", "identifier": "Ａ－００７", "liquidity": "1000", "sku_price": "1.5"}
    assert row.evidence["_normalization"]["sku"]["original"] == "1E3"
    assert row.evidence["_normalization"]["id"]["original"] == "+17"


def test_business_keys_do_not_silently_collapse_in_storage_and_jsonl(tmp_path: Path):
    source_rows = [{"catalog_ref": "+17", "sku": "1E3", "identifier": "Ａ－００７", "quantity": "1E3"},
                   {"catalog_ref": "17", "sku": "1000", "identifier": "Ａ-007", "quantity": "2E3"}]
    source = tmp_path / "identifiers.json"
    source.write_text(json.dumps({"rows": source_rows}, ensure_ascii=False), encoding="utf-8")
    task = tmp_path / "task.yaml"
    task.write_text(yaml.safe_dump({
        "project": {"name": "opaque", "task_id": "opaque", "workspace": "work"},
        "updates": {"identity_fields": ["catalog_ref"]},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$.rows[*]"},
        "export": {"formats": ["jsonl"]},
    }), encoding="utf-8")
    outcome = ApplicationService(task).run()
    assert (outcome["status"], outcome["records"], outcome["errors"]) == ("succeeded", 2, 0)
    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        stored = [json.loads(row["data_json"]) for row in state.rows("SELECT data_json FROM records")]
        identities = state.rows("SELECT DISTINCT identity FROM entity_observations WHERE run_id=?", (outcome["run_id"],))
    assert len(identities) == 2
    delivered = [json.loads(line)["data"] for line in Path(outcome["export"]["files"]["jsonl"]).read_text(encoding="utf-8").splitlines()]
    expected = [dict(row, quantity=amount) for row, amount in zip(source_rows, ("1000", "2000"), strict=True)]
    for rows in (stored, delivered):
        assert sorted(rows, key=lambda row: row["catalog_ref"]) == expected
