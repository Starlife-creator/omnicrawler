"""JSON field presence is distinct from its value, including through persisted exports."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction.extractors import JSONProcessor


def process(payload, fields, **config):
    settings = {"mode": "json", "item_path": "$.items[*]", "fields": fields, **config}
    response = FetchResult(
        CrawlRequest("https://fixture.invalid/items"),
        "https://fixture.invalid/items",
        200,
        {"content-type": "application/json"},
        json.dumps(payload).encode(),
        0,
    )
    return JSONProcessor(SimpleNamespace(section=lambda key: settings if key == "extract" else {})).process(
        response
    )


def values(result):
    return [row.data for row in result.records]


def test_default_preserves_selected_null_but_never_creates_absent_fields():
    raw = {
        "items": [
            {"id": 1, "value": None, "nested": {"a": None}},
            {"id": 2, "nested": {}},
            {"id": 3, "value": False},
            {"id": 4, "value": 0},
            {"id": 5, "value": ""},
            {"id": 6, "value": []},
        ]
    }
    actual = process(
        raw, {"id": "id", "value": {"path": "value"}, "short": "nested.a", "missing": "no.such.path"}
    )
    assert values(actual) == [
        {"id": 1, "value": None, "short": None},
        {"id": 2},
        {"id": 3, "value": False},
        {"id": 4, "value": 0},
        {"id": 5, "value": ""},
        {"id": 6, "value": []},
    ]
    assert actual.records[0].evidence["value"]["matches"] == 1
    assert actual.records[1].evidence["value"]["matches"] == 0
    assert actual.records[2].data["value"] is False and type(actual.records[3].data["value"]) is int


@pytest.mark.parametrize("usable", [0, False, "", [], {"x": 1}])
def test_scalar_alias_prefers_any_available_non_null_without_truthiness(usable):
    response = process(
        {"items": [{"a": None, "b": usable}, {"c": None}, {}]},
        {"v": {"paths": ["a", "b", "c"]}, "legacy": {"paths": ["a", "b", "c"], "preserve_null": False}},
    )
    assert values(response) == [{"v": usable, "legacy": usable}, {"v": None}, {}]
    assert response.records[0].evidence["v"]["path"] == "b"
    assert response.records[1].evidence["v"]["path"] == "c"
    assert response.records[2].evidence["v"]["matches"] == 0


def test_all_keeps_array_shape_and_distinguishes_absent_from_explicit_empty():
    fields = {
        "many": {"paths": ["first[*]", "second[*]"], "all": True},
        "all_ids": {"path": "ids[*]", "all": True},
        "original_array": {"path": "ids", "preserve_null": False},
    }
    raw = {
        "items": [
            {"ids": [None, 0, False], "second": []},
            {"ids": []},
            {},
            {"first": [], "second": [None, "x"]},
        ]
    }
    rows = values(process(raw, fields))
    assert rows == [
        {"many": [], "all_ids": [None, 0, False], "original_array": [None, 0, False]},
        {"all_ids": [], "original_array": []},
        {},
        {"many": [None, "x"]},
    ]
    assert rows[0]["all_ids"][2] is False


def test_null_items_never_create_records_or_confirm_empty_coverage():
    raw = {"items": [None, {"v": None}, None, {"v": False}]}
    assert values(process(raw, {"v": "v"})) == [{"v": None}, {"v": False}]
    assert values(process(raw, {})) == [{"v": None}, {"v": False}]
    assert values(process({"items": [None, 0, False, ""]}, {"scalar": "$"})) == [
        {"scalar": 0},
        {"scalar": False},
        {"scalar": ""},
    ]
    assert not process({"items": [None]}, {"v": "v"}).confirmed_empty
    assert not process({"error": {"code": "badPage"}}, {"v": "v"}).confirmed_empty
    strict = {"processor_options": {"collection_contract": {"object_array": True}}}
    assert process({"items": []}, {"v": "v"}, **strict).confirmed_empty
    for bad in (raw, {"error": {"code": "badPage"}}, {"items": None}):
        with pytest.raises(ValueError, match="对象数组"):
            process(bad, {"v": "v"}, **strict)


def test_sqlite_jsonl_and_local_source_preserve_default(tmp_path):
    from omnicrawler.services.application_service import ApplicationService
    from omnicrawler.state import StateStore

    inp = tmp_path / "rows.json"
    inp.write_text(
        json.dumps(
            {
                "items": [
                    None,
                    {"id": "null", "v": None},
                    {"id": "missing"},
                    {"id": "zero", "v": 0},
                    {"id": "false", "v": False},
                    {"id": "empty", "v": ""},
                ]
            }
        ),
        encoding="utf8",
    )
    conf = {
        "project": {"name": "presence", "workspace": "work"},
        "source": {"kind": "file", "local_files": [inp.name]},
        "extract": {"mode": "json", "item_path": "$.items[*]", "fields": {"id": "id", "v": "v"}},
        "export": {"formats": ["jsonl"]},
    }
    task = tmp_path / "t.yaml"
    task.write_text(yaml.safe_dump(conf), encoding="utf8")
    report = ApplicationService(task).run()
    assert (report["status"], report["records"], report["errors"]) == ("succeeded", 5, 0)
    with StateStore(tmp_path / "work" / "state.sqlite3") as db:
        stored = [
            json.loads(row["data_json"]) for row in db.rows("SELECT data_json FROM records ORDER BY rowid")
        ]
    emitted = [
        json.loads(line)["data"]
        for line in Path(report["export"]["files"]["jsonl"]).read_text("utf8").splitlines()
    ]
    expected = {
        "null": {"id": "null", "v": None},
        "missing": {"id": "missing"},
        "zero": {"id": "zero", "v": 0},
        "false": {"id": "false", "v": False},
        "empty": {"id": "empty", "v": ""},
    }
    for found in (stored, emitted):
        assert {row["id"]: row for row in found} == expected
        assert all(type(row["v"]) is int for row in found if row["id"] == "zero")
