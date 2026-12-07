"""Public readers must not combine record files from different exports."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler import sdk


def test_reader_follows_offline_export_when_formats_change(tmp_path: Path) -> None:
    workspace = tmp_path / "work"
    config = tmp_path / "task.yaml"
    reader = sdk.DatasetReader(workspace)

    def run(title: str, formats: str) -> dict:
        name = f"{title}.json"
        (tmp_path / name).write_text(json.dumps({"items": [{"title": title}]}), encoding="utf-8")
        config.write_text(
            f"project: {{name: SDK, workspace: {json.dumps(str(workspace))}}}\n"
            f"source: {{kind: file, local_files: [{name}]}}\n"
            'extract: {mode: json, item_path: "$.items[*]", enrich: false}\n'
            "crawl: {max_pages: 1, max_depth: 0, concurrency: 1}\n"
            f"outputs: {{{formats}, xlsx: false}}\n",
            encoding="utf-8",
        )
        return sdk.run(config)

    first = run("older", "jsonl: true, csv: false")
    assert first["status"] == "succeeded"
    assert [row["run_id"] for row in reader.records()] == [first["run_id"]]
    jsonl = workspace / "output" / "records.jsonl"
    previous = jsonl.read_bytes()

    second = run("newer", "jsonl: false, csv: true")
    assert second["status"] == "succeeded" and second["run_id"] != first["run_id"]
    assert second["export"]["records"] == 1 and "jsonl" not in second["export"]["files"]
    assert jsonl.read_bytes() == previous  # A retained old file is not part of the new export.
    assert [(row.get("data") or row)["title"] for row in reader.records()] == ["newer"]


def _summary(root: Path, files: dict[str, str]) -> None:
    (root / "summary.json").write_text(json.dumps({"files": files}), encoding="utf-8")


def test_reader_recognizes_current_formats_after_move(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    (output / "records.jsonl").write_text('{"title": "old"}\n', encoding="utf-8")
    (output / "records.csv").write_text("title\nnew\n", encoding="utf-8")
    _summary(output, {"csv": r"C:\previous\workspace\output\records.csv"})

    for root in (tmp_path, output):
        assert list(sdk.DatasetReader(root).records()) == [{"title": "new"}]


def test_reader_without_current_record_formats_ignores_leftovers(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    (output / "records.jsonl").write_text('{"title": "old"}\n', encoding="utf-8")
    (tmp_path / "records.csv").write_text("title\nold-root\n", encoding="utf-8")
    _summary(output, {"xlsx": str(output / "records.xlsx")})

    assert list(sdk.DatasetReader(tmp_path).records()) == []


def test_reader_distinguishes_missing_current_file_from_empty_export(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    (output / "records.jsonl").write_text('{"title": "old"}\n', encoding="utf-8")
    _summary(output, {"csv": str(output / "records.csv")})

    with pytest.raises(FileNotFoundError, match=r"records\.csv"):
        list(sdk.DatasetReader(tmp_path).records())


@pytest.mark.parametrize("contents", ["{", "[]", '{"files": null}'])
def test_reader_rejects_unreadable_summary_instead_of_guessing(tmp_path: Path, contents: str) -> None:
    output = tmp_path / "output"
    output.mkdir()
    (output / "records.jsonl").write_text('{"title": "old"}\n', encoding="utf-8")
    (output / "summary.json").write_text(contents, encoding="utf-8")

    with pytest.raises(ValueError, match=r"summary\.json"):
        list(sdk.DatasetReader(tmp_path).records())


def test_reader_prefers_published_jsonl_then_accepts_published_csv(tmp_path: Path) -> None:
    jsonl = tmp_path / "records.jsonl"
    csv = tmp_path / "records.csv"
    _summary(tmp_path, {"csv": csv.name, "jsonl": jsonl.name})
    csv.write_text("value\ncsv\n", encoding="utf-8")
    reader = sdk.DatasetReader(tmp_path)
    assert list(reader.records()) == [{"value": "csv"}]

    jsonl.write_text('{"value": "jsonl"}\n', encoding="utf-8")
    assert list(reader.records()) == [{"value": "jsonl"}]


@pytest.mark.parametrize("reference", [None, "another.csv"])
def test_reader_rejects_mismatched_file_reference(tmp_path: Path, reference: str | None) -> None:
    (tmp_path / "records.csv").write_text("value\nretained\n", encoding="utf-8")
    (tmp_path / "summary.json").write_text(json.dumps({"files": {"csv": reference}}), encoding="utf-8")
    with pytest.raises(ValueError, match=r"summary\.json"):
        list(sdk.DatasetReader(tmp_path).records())


def test_legacy_record_file_without_summary_is_still_readable(tmp_path: Path) -> None:
    (tmp_path / "records.jsonl").write_text('{"value": 42}\n', encoding="utf-8")
    assert list(sdk.DatasetReader(tmp_path).records()) == [{"value": 42}]
