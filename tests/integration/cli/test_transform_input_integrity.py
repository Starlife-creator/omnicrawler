"""Exercise the real transform command and inspect the delivered file or preserved predecessor."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler import cli


def _transform(source, target, *options, capsys, fails=False):
    args = ["transform", str(source), str(target), "--confirm", "--json", *options]
    if fails:
        with pytest.raises(SystemExit) as raised:
            cli.main(args)
        assert raised.value.code == 1
    else:
        cli.main(args)
    return json.loads(capsys.readouterr().out)


def _xlsx(path, rows, *, streaming=False):
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook(write_only=streaming)
    sheet = book.create_sheet() if streaming else book.active
    for row in rows:
        sheet.append(row)
    book.save(path)
    book.close()


def _records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("suffix", ["csv", "xlsx"])
@pytest.mark.parametrize("policy", ["abort", "skip"])
def test_ambiguous_header_cannot_publish_a_last_column_wins_result(tmp_path: Path, capsys, suffix, policy):
    source = tmp_path / f"source.{suffix}"
    if suffix == "csv":
        source.write_text("id,price,price\nX,19,7\n", encoding="utf-8")
    else:
        _xlsx(source, [["id", "price", "price"], ["X", 19, 7]])
    target = tmp_path / "receipt.jsonl"
    target.write_bytes(b"previous delivery\n")
    result = _transform(source, target, "--sort", "id", "--on-error", policy, capsys=capsys, fails=True)
    message = result["error"]["message"]
    assert "price" in message and "第 2 列" in message and "第 3 列" in message
    assert target.read_bytes() == b"previous delivery\n"


@pytest.mark.parametrize("policy", ["abort", "skip"])
def test_surplus_csv_cell_is_never_an_anonymous_column(tmp_path: Path, capsys, policy):
    source = tmp_path / "source.csv"
    source.write_bytes(b'id,price,note\r\none,19,"two\r\nlines"\r\n\r\nbad,7,extra,unmapped\r\nshort,5\r\nlast,11,\r\n')
    target = tmp_path / "receipt.jsonl"
    target.write_bytes(b"previous delivery\n")
    options = ["--on-error", "abort"] if policy == "abort" else []  # skip is the CLI default
    result = _transform(source, target, "--map", "label = trim(id)", *options, capsys=capsys, fails=bool(options))
    if policy == "abort":
        assert "第 5 行" in result["error"]["message"]
        assert target.read_bytes() == b"previous delivery\n"
    else:
        assert result["rows"] == 3 and result["rejected_records"] == 1
        sample, = result["rejection_samples"]
        assert sample["line"] == 5 and "4" in sample["reason"] and "3" in sample["reason"]
        rows = _records(target)
        assert [(r["id"], r["note"]) for r in rows] == [("one", "two\r\nlines"), ("short", None), ("last", "")]
        assert all("null" not in row for row in rows)


def test_all_rejected_source_explains_why_aggregation_has_no_input(tmp_path, capsys):
    source = tmp_path / "source.csv"
    source.write_text("price\n7,19\n", encoding="utf-8")
    target = tmp_path / "receipt.jsonl"
    result = _transform(source, target, "--agg", "count", capsys=capsys, fails=True)
    assert "第 2 行" in result["error"]["message"] and not target.exists()


@pytest.mark.parametrize("streaming", [False, True])
def test_xlsx_late_unnamed_column_keeps_its_value_with_or_without_declared_dimensions(tmp_path, capsys, streaming):
    source = tmp_path / "source.xlsx"
    _xlsx(source, [["id"], ["A"], ["B", 29]], streaming=streaming)
    target = tmp_path / "receipt.jsonl"
    _transform(source, target, "--sort", "id", capsys=capsys)
    first, second = _records(target)
    assert first["id"] == "A" and first.get("col_1") is None
    assert second["id"] == "B" and second["col_1"] == 29


@pytest.mark.parametrize("streaming", [False, True])
def test_unnamed_xlsx_column_cannot_overwrite_an_explicit_positional_label(tmp_path, capsys, streaming):
    source = tmp_path / "source.xlsx"
    _xlsx(source, [["col_1"], ["A"], ["B", 29]], streaming=streaming)
    target = tmp_path / "receipt.jsonl"
    result = _transform(source, target, "--sort", "col_1", capsys=capsys, fails=True)
    assert "col_1" in result["error"]["message"] and not target.exists()


@pytest.mark.parametrize("policy", ["abort", "skip"])
def test_value_error_policy_applies_before_replacing_output(tmp_path: Path, capsys, policy):
    source = tmp_path / "source.jsonl"
    source.write_text('{"qty":4}\n{"qty":0}\n{"qty":5}\n', encoding="utf-8")
    target = tmp_path / "receipt.jsonl"
    target.write_bytes(b"previous delivery\n")
    result = _transform(
        source, target, "--map", "rate = 20 / qty", "--batch-size", "1", "--on-error", policy,
        capsys=capsys, fails=policy == "abort",
    )
    if policy == "abort":
        assert "第 2 条" in result["error"]["message"] and "rate_parsed" in result["error"]["message"]
        assert target.read_bytes() == b"previous delivery\n"
    else:
        assert [row["rate_parsed"] for row in _records(target)] == [5, None, 4]
        assert result["eval_failures"] == 1 and result["rejected_records"] == 0


@pytest.mark.parametrize("policy", ["skip", "abort"])
def test_bad_utf8_in_one_jsonl_line_obeys_the_row_policy(tmp_path, capsys, policy):
    source = tmp_path / "source.ndjson"
    # The decoder can read all of these in one buffer. U+FFFD in valid UTF-8 is real data.
    source.write_bytes(
        '{"id":"B","note":"雪🌱"}\r\n\r\n'.encode()
        + b'{"id":"corrupt","note":"\xff"}\r\n'
        + '{"id":"A","note":"\ufffd"}'.encode()
    )
    target = tmp_path / "receipt.jsonl"
    target.write_bytes(b"previous delivery\n")
    options = ["--on-error", "abort"] if policy == "abort" else []
    result = _transform(source, target, "--sort", "id", *options, capsys=capsys, fails=bool(options))
    if policy == "abort":
        error = result["error"]
        assert "行 3" in error["message"] and "UTF-8" in error["message"]
        assert error["is_retryable"] is False
        assert target.read_bytes() == b"previous delivery\n"
    else:
        assert result["rows"] == 2 and result["rejected_records"] == 1
        sample, = result["rejection_samples"]
        assert sample["line"] == 3 and "UTF-8" in sample["reason"]
        assert _records(target) == [{"id": "A", "note": "\ufffd"}, {"id": "B", "note": "雪🌱"}]


def test_zero_batch_size_cannot_bypass_mapping_all_rows(tmp_path, capsys):
    source = tmp_path / "source.jsonl"
    source.write_text('{"qty":4}\n', encoding="utf-8")
    target = tmp_path / "receipt.jsonl"
    result = _transform(source, target, "--map", "rate = 20 / qty", "--batch-size", "0", capsys=capsys, fails=True)
    assert "--batch-size" in result["error"]["message"] and not target.exists()


@pytest.mark.parametrize("in_place", [False, True])
@pytest.mark.parametrize("policy", ["skip", "abort"])
def test_map_never_overwrites_an_existing_source_column(tmp_path, capsys, policy, in_place):
    source = tmp_path / "in.jsonl"
    source.write_bytes(b'{"qty":2}\n{"qty":3,"qty_parsed":"reviewed"}\n')
    target = source if in_place else tmp_path / "out.jsonl"
    if not in_place:
        target.write_bytes(b"previous delivery\n")
    original = target.read_bytes()
    result = _transform(
        source, target, "--map", "qty = qty * 10", "--on-error", policy, "--batch-size", "1",
        capsys=capsys, fails=True,
    )
    message = result["error"]["message"]
    assert "第 2 条" in message and "qty_parsed" in message and "--map" in message
    assert target.read_bytes() == original


def test_renamed_mapping_keeps_the_existing_column_and_writes_the_new_one(tmp_path, capsys):
    source, target = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    source.write_text('{"qty":3,"qty_parsed":"reviewed"}\n', encoding="utf-8")
    result = _transform(source, target, "--map", "revised = qty * 10", capsys=capsys)
    assert result["columns_added"] == ["revised_parsed"]
    assert _records(target) == [{"qty": 3, "qty_parsed": "reviewed", "revised_parsed": 30}]


@pytest.mark.parametrize(("source_name", "target_name", "flags"), [
    ("input", "output", ("--from", "csv", "--to", "jsonl")),
    ("input.jsonl", "output.csv", ("--from", " .CsV ", "--to", "NdJsOn")),
    ("input.CSV", "output.NDJSON", ()),
])
def test_format_override_and_suffix_detection_select_the_intended_io(tmp_path, capsys, source_name, target_name, flags):
    source, target = tmp_path / source_name, tmp_path / target_name
    source.write_text("id,price\nB,7\nA,19\n", encoding="utf-8")
    result = _transform(source, target, "--sort", "id", *flags, capsys=capsys)
    assert result["written"] and result["rows"] == 2
    assert _records(target) == [{"id": "A", "price": "19"}, {"id": "B", "price": "7"}]


@pytest.mark.parametrize("flag", ["--from", "--to"])
def test_unknown_explicit_format_never_falls_back_to_the_filename(tmp_path, capsys, flag):
    source, target = tmp_path / "in.csv", tmp_path / "out.jsonl"
    source.write_text("id\nA\n", encoding="utf-8")
    target.write_bytes(b"previous delivery\n")
    error = _transform(source, target, "--sort", "id", flag, "unknown", capsys=capsys, fails=True)
    assert "unknown" in error["error"]["message"]
    assert target.read_bytes() == b"previous delivery\n"


@pytest.mark.parametrize(("format_name", "dependency"), [("xlsx", "openpyxl"), ("db", "duckdb"), ("parquet", "pyarrow")])
def test_binary_table_keeps_its_contents_without_a_filename_extension(tmp_path, capsys, format_name, dependency):
    pytest.importorskip(dependency)
    source, binary, target = tmp_path / "in.jsonl", tmp_path / "snapshot", tmp_path / "result.jsonl"
    source.write_text('{"id":"B","qty":3}\n{"id":"A","qty":7}\n', encoding="utf-8")
    _transform(source, binary, "--sort", "id", "--to", format_name, capsys=capsys)
    _transform(binary, target, "--sort", "id", "--from", format_name, capsys=capsys)
    assert [(row["id"], row["qty"]) for row in _records(target)] == [("A", 7), ("B", 3)]
