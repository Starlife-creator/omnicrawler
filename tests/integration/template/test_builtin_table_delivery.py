"""Exercise the bundled table template through task loading and data export."""

import csv
import json
from pathlib import Path

import yaml
from openpyxl import load_workbook

from omnicrawler.services.application_service import ApplicationService
from omnicrawler.templates.template_catalog import bundled_template_catalog


def test_builtin_html_table_delivers_spans_and_padded_codes(tmp_path: Path) -> None:
    config = bundled_template_catalog().render("generic/html-table", {"seed_url": "https://example.org/table"})
    config["project"].update(root=".", workspace="work")
    config["source"] = {"kind": "file", "local_files": ["table.html"]}
    config["updates"] = {"identity_fields": ["Sku"]}
    (tmp_path / "table.html").write_text(
        """<table>
        <thead><tr><th>Group</th><th>Sku</th><th>Count</th></tr></thead>
        <tbody><tr><td rowspan="2">A</td><td>00007</td><td>1</td></tr>
        <tr><td>7</td><td>2</td></tr></tbody>
        </table>""",
        encoding="utf-8",
    )
    task = tmp_path / "task.yaml"
    task.write_text(yaml.safe_dump(config), encoding="utf-8")

    result = ApplicationService(task).run()
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", 2, 0)
    files = result["export"]["files"]
    rows = [json.loads(line) for line in Path(files["jsonl"]).read_text(encoding="utf-8").splitlines()]
    assert [(row["data"]["Group"], row["data"]["Sku"]) for row in rows] == [("A", "00007"), ("", "7")]
    assert rows[0]["evidence"]["_table_structure"]["spanned_cells"] == [
        {"column": "Group", "colspan": 1, "rowspan": 2},
    ]
    assert rows[1]["evidence"]["_table_structure"]["covered_columns"] == ["Group"]
    assert rows[0]["record_id"] != rows[1]["record_id"]

    with Path(files["csv"]).open(encoding="utf-8-sig", newline="") as stream:
        assert [row["Sku"] for row in csv.DictReader(stream)] == ["00007", "7"]

    book = load_workbook(files["xlsx"], read_only=True, data_only=True)
    try:
        values = book.active.values
        sku_column = next(values).index("Sku")
        assert [row[sku_column] for row in values] == ["00007", "7"]
    finally:
        book.close()
