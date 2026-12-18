"""The native workbook writes declared record headings as literal XML text."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline


def test_native_xlsx_schema_headings_stay_literal(tmp_path: Path) -> None:
    # An ordinary invented label, not an expression or an evaluated payload.
    literal = "= 目录标签（原样）"
    record = {literal: "owned label", "plain": "ordinary label", "#REF!": "error-like label"}
    source = tmp_path / "local.json"
    source.write_text(json.dumps([record], ensure_ascii=False), encoding="utf-8")
    task = tmp_path / "task.json"
    task.write_text(json.dumps({
        "project": {"name": "owned-literal-headings", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {}},
        "ai": {"mode": "disabled"}, "updates": {"enabled": False},
        "plugins": {"paths": [], "enabled_market_plugins": []},
        "egress": {"enabled": False},
        "outputs": {"xlsx": True, "verify_records_xlsx": True, "csv": False, "jsonl": False},
    }), encoding="utf-8")
    config = load_config(task)
    with Pipeline(config) as pipeline:
        result = pipeline.run()
        assert result["status"] == "succeeded"
        delivery = result["export"]
        assert delivery["delivery"]["records_xlsx_readback"] == {"status": "matched", "records": 1}
        assert "csv" not in delivery["files"] and "jsonl" not in delivery["files"]
        run_id = result["run_id"]
        key = f"{run_id}:export:default"
        proof = pipeline.state.checkpoint(run_id, "export_input", key)
        assert proof and proof["status"] == "succeeded"
        workbook = Path(delivery["files"]["xlsx"])
        assert workbook == config.workspace / "output" / "extraction_results.xlsx"
        assert 0 < workbook.stat().st_size < 64 * 1024
        contents = workbook.read_bytes()
        assert proof["payload"]["output_receipts"][workbook.name] == {
            "size": len(contents), "sha256": hashlib.sha256(contents).hexdigest(),
        }
    # Inspect only our tiny workbook's own first physical worksheet, not an app.
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with ZipFile(workbook) as archive:
        assert archive.getinfo("xl/worksheets/sheet1.xml").file_size < 64 * 1024
        sheet = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    heading, row = sheet.findall("m:sheetData/m:row", ns)
    columns = {cell.findtext("m:is/m:t", namespaces=ns): cell for cell in heading}
    for label, value in record.items():
        cell = columns[label]
        assert cell.get("t") == "inlineStr" and cell.find("m:f", ns) is None
        address = cell.attrib["r"]
        assert address.endswith("1")
        data_cell, = [item for item in row if item.get("r") == address[:-1] + "2"]
        assert data_cell.findtext("m:is/m:t", namespaces=ns) == value
