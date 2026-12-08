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
