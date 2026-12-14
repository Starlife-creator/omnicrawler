"""A display-price contract survives collection, normalization and the final formats."""
import csv
import json
from pathlib import Path

import pytest
import yaml
from openpyxl import load_workbook

from omnicrawler.core.models import ExtractedRecord
from omnicrawler.quality.normalizers import NormalizePolicy, normalize_records
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore
from omnicrawler.templates.template_catalog import bundled_template_catalog


@pytest.mark.parametrize("declared", ["text", "string"])
def test_inference_does_not_override_declared_currency_text(declared: str) -> None:
    row = ExtractedRecord("https://example.invalid/", "price", {
        "raw": "$12.00", "amount": "$12.00", "legacy": "$12.00",
    })
    normalize_records([row], fields={"raw": {"type": declared}, "amount": {"type": declared},
                                      "legacy": {}}, policy=NormalizePolicy(types={"amount": "money"}))
    # Numeric consumers keep their column; undeclared monetary inference also delivers its display.
    assert row.data == {"raw": "$12.00", "amount": "12", "legacy": "12", "legacy_raw": "$12.00"}


def test_price_recipe_preserves_source_currency_in_sqlite_and_exports(tmp_path: Path) -> None:
    cfg = bundled_template_catalog().render("recipes/ecommerce-price-tracker", {"seed_url": "https://example.invalid/"})
    cfg["project"].update(root=".", workspace="work")
    cfg["source"] = {"kind": "file", "local_files": ["prices.html"]}
    # The page is synthetic and already rendered. Never launch a browser or visit a site.
    cfg["crawl"].update(max_pages=1, max_depth=0)
    (tmp_path / "prices.html").write_text(
        '<!doctype html><meta charset="utf-8"><div class="product-card">'
        '<span class="product-name">Fixture</span><span class="price">£51.77</span>'
        '<span class="old-price">$63.00</span></div>', encoding="utf-8")
    task = tmp_path / "task.yaml"
    task.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    result = ApplicationService(task).run()
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", 1, 0)
    files = result["export"]["files"]
    fields = ["price_raw", "old_price_raw", "price", "old_price"]
    expected = ["£51.77", "$63.00", "51.77", "63"]

    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        saved, = state.rows("SELECT data_json FROM records WHERE run_id=?", (result["run_id"],))
        data = json.loads(saved["data_json"])
        assert [data[f] for f in fields] == expected
        # Both source symbols are observations; neither is an inferred ISO code.
        assert data.get("currency") in ("", None)
    exported, = [json.loads(s)["data"] for s in Path(files["jsonl"]).read_text(encoding="utf-8").splitlines()]
    assert [exported[f] for f in fields] == expected
    with Path(files["csv"]).open(encoding="utf-8-sig", newline="") as stream:
        row, = csv.DictReader(stream)
        assert [row[f] for f in fields] == expected
    book = load_workbook(files["xlsx"], read_only=True, data_only=True)
    try:
        header, row = book.active.values
        assert [str(row[header.index(f)]) for f in fields] == expected
    finally:
        book.close()


def test_undeclared_prices_and_opaque_ids_survive_real_json_file_delivery(tmp_path: Path) -> None:
    fixture = Path(__file__).parents[2] / "fixtures" / "source_quality" / "decimal-price-delivery.json"
    (tmp_path / fixture.name).write_bytes(fixture.read_bytes())
    raw = json.loads(fixture.read_text(encoding="utf-8"))["items"]
    task = tmp_path / "task.yaml"
    config = {
        "project": {"name": "fidelity", "workspace": "work"},
        "source": {"kind": "file", "local_files": [fixture.name]},
        "extract": {"mode": "json", "item_path": "$.items[*]"},
        "export": {"formats": ["jsonl", "csv", "xlsx"]},
    }
    task.write_text(yaml.safe_dump(config), encoding="utf-8")
    outcome = ApplicationService(task).run()
    assert (outcome["status"], outcome["records"], outcome["errors"]) == ("succeeded", len(raw), 0)
    amounts = ["1234.56", "12345678901234567890123456789.12", "123456789012345678901234567891200", "51.77", "51.77"]
    expected = {r["id"]: dict(r, amount=n, amount_raw=r["amount"]) for r, n in zip(raw, amounts, strict=True)}
    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        stored = [json.loads(row["data_json"]) for row in state.rows("SELECT data_json FROM records")]
    files = outcome["export"]["files"]
    delivered = [json.loads(line)["data"] for line in Path(files["jsonl"]).read_text("utf-8").splitlines()]
    for rows in (stored, delivered):
        actual = {row["id"]: row for row in rows}
        assert actual == expected
        assert actual["900719925474099312345"]["observation"] is False
        assert type(actual["０１７"]["observation"]) is int

    with Path(files["csv"]).open(encoding="utf-8-sig", newline="") as stream:
        csv_rows = list(csv.DictReader(stream))
    book = load_workbook(files["xlsx"], read_only=True, data_only=True)
    try:
        header, *values = book.active.values
        excel_rows = [dict(zip(header, row, strict=True)) for row in values]
    finally:
        book.close()
    for rows in (csv_rows, excel_rows):
        assert {row["id"]: (row["amount"], row["amount_raw"]) for row in rows} == {
            key: (row["amount"], row["amount_raw"]) for key, row in expected.items()
        }


@pytest.mark.parametrize("as_text", [False, True])
def test_display_column_collision_respects_supplier_type(tmp_path: Path, as_text: bool) -> None:
    # The destination of an inferred amount is independent of the supplier field's own contract.
    row = {"price": "$51.77", "price_raw": "£49.00"}
    (tmp_path / "prices.json").write_text(json.dumps([row]), encoding="utf-8")
    fields = {key: {"path": key} for key in row}
    if as_text:
        fields["price_raw"]["type"] = "text"
    config = {
        "project": {"name": "collision", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["prices.json"]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": fields},
        "export": {"formats": ["jsonl", "csv", "xlsx"]},
    }
    task = tmp_path / "task.yaml"
    task.write_text(yaml.safe_dump(config), encoding="utf-8")
    result = ApplicationService(task).run()
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", 1, 0)
    expected = {"price": "51.77", "price_raw": "£49.00" if as_text else "49", "price_raw_2": "$51.77"}
    if not as_text:
        expected["price_raw_raw"] = "£49.00"
    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        saved, = state.rows("SELECT data_json, evidence_json FROM records WHERE run_id=?", (result["run_id"],))
        assert json.loads(saved["data_json"]) == expected
        notes = json.loads(saved["evidence_json"])["_normalization"]
    for key, source in row.items():
        if key == "price_raw" and as_text:
            assert key not in notes
        else:
            assert expected[notes[key]["source_display_field"]] == notes[key]["original"] == source
    files = result["export"]["files"]
    record, = Path(files["jsonl"]).read_text(encoding="utf-8").splitlines()
    assert json.loads(record)["data"] == expected
    with Path(files["csv"]).open(encoding="utf-8-sig", newline="") as stream:
        csv_row, = csv.DictReader(stream)
    book = load_workbook(files["xlsx"], read_only=True, data_only=False)
    try:
        header, values = book.active.values
        excel_row = dict(zip(header, values, strict=True))
    finally:
        book.close()
    for delivered in (csv_row, excel_row):
        assert {key: delivered[key] for key in expected} == expected
        assert ("price_raw_raw" in delivered) == (not as_text)
