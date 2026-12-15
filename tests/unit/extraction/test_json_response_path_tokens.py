"""Scope JSONPath token reuse to one response without caching values or errors."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction import extractors

_ITEM_PATH = "$.items[*]"


def _processor(tmp_path: Path, fields: dict[str, Any]) -> extractors.JSONProcessor:
    return extractors.JSONProcessor(AppConfig(
        path=tmp_path / "task.yaml", root=tmp_path, workspace=tmp_path,
        raw={"source": {"kind": "file"}, "extract": {"item_path": _ITEM_PATH, "fields": fields}},
    ))


def _response(tmp_path: Path, rows: list[dict[str, Any]]) -> FetchResult:
    url = (tmp_path / "fixture.json").as_uri()
    return FetchResult(CrawlRequest(url), url, 200, {"content-type": "application/json"},
                       json.dumps({"items": rows}).encode(), 0)


@pytest.fixture
def split_count(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    calls: Counter[str] = Counter()
    real = extractors._split_path

    def count(path: str) -> list[extractors.Segment]:
        calls[path] += 1
        return real(path)

    monkeypatch.setattr(extractors, "_split_path", count)
    return calls


def test_same_response_reuses_only_tokens_and_next_response_starts_clean(
    tmp_path: Path, split_count: Counter[str],
) -> None:
    fields = {
        "primary": {"paths": ["$.preferred", "$.alias"]},
        "selection": {"path": "$.values[0:2]", "all": True},
        "empty_check": {"path": "$.members[*]", "all": True},
        "literal": "$['a..b']",
        "numeric_string": "$.map.00",
    }
    processor = _processor(tmp_path, fields)
    def item(n: int, members: list[str]) -> dict[str, Any]:
        return {"preferred": None if n % 2 else n, "alias": -n,
                "values": [n, False, n + 10], "members": members, "a..b": n, "map": {"0": 0, "00": n}}
    for start in (2, 42):
        result = processor.process(_response(tmp_path, [item(start, []), item(start + 1, [str(start)])]))
        assert [r.data for r in result.records] == [
            {"primary": start, "selection": [start, False], "empty_check": [],
             "literal": start, "numeric_string": start},
            {"primary": -start - 1, "selection": [start + 1, False], "empty_check": [str(start)],
             "literal": start + 1, "numeric_string": start + 1},
        ]
        assert [r.evidence["primary"]["path"] for r in result.records] == ["$.preferred", "$.alias"]
        assert [r.evidence["empty_check"]["matches"] for r in result.records] == [0, 1]
    assert split_count == Counter(dict.fromkeys((
        _ITEM_PATH, "$.preferred", "$.alias", "$.values[0:2]", "$.members[*]", "$.members", "$['a..b']", "$.map.00",
    ), 2))


def test_entry_cap_falls_back_without_losing_valid_rows(tmp_path: Path, split_count: Counter[str]) -> None:
    keys = [f"k{i:02d}" for i in range(70)]
    fields = {key: f"$.{key}" for key in keys}
    rows = [{key: n * 100 + i for i, key in enumerate(keys)} for n in range(3)]
    result = _processor(tmp_path, fields).process(_response(tmp_path, rows))
    assert [r.data for r in result.records] == rows
    assert split_count[_ITEM_PATH] == 1
    assert [split_count[f"$.{key}"] for key in keys] == [1] * 63 + [3] * 7


def test_character_budget_counts_raw_keys_and_token_strings(tmp_path: Path, split_count: Counter[str]) -> None:
    keys = [f"{i:02d}" + "汉" * 243 for i in range(24)]
    fields = {f"k{i}": f"$['{key}']" for i, key in enumerate(keys)}
    rows = [{key: n * 100 + i for i, key in enumerate(keys)} for n in range(3)]
    result = _processor(tmp_path, fields).process(_response(tmp_path, rows))
    assert [r.data for r in result.records] == [
        {f"k{i}": n * 100 + i for i in range(len(keys))} for n in range(3)
    ]
    # Each field occupies 250 key-path characters plus 245 token characters.
    assert [split_count[path] for path in fields.values()] == [1] * 16 + [3] * 8


def test_overlength_path_still_works_and_does_not_displace_short_paths(
    tmp_path: Path, split_count: Counter[str],
) -> None:
    key = "x" * 270
    long_path = f"$['{key}']"
    fields = {"long": long_path, "short": "$.short"}
    result = _processor(tmp_path, fields).process(_response(tmp_path, [{key: 1, "short": 2}, {key: 3, "short": 4}]))
    assert [r.data for r in result.records] == [{"long": 1, "short": 2}, {"long": 3, "short": 4}]
    assert split_count[long_path] == 2 and split_count["$.short"] == 1


@pytest.mark.parametrize("invalid", ["$..id", "$.rows[::0]", "$.id]", "$.id "])
def test_invalid_fallback_remains_lazy_and_exact(
    tmp_path: Path, split_count: Counter[str], invalid: str,
) -> None:
    processor = _processor(tmp_path, {"id": {"paths": ["$.id", invalid]}})
    result = processor.process(_response(tmp_path, [{"id": 0}, {"id": False}]))
    assert [type(r.data["id"]) for r in result.records] == [int, bool]
    assert split_count[invalid] == 0
    with pytest.raises(ValueError) as standalone:
        extractors.json_path({}, invalid)
    before = split_count[invalid]
    for _ in range(2):
        with pytest.raises(ValueError) as in_response:
            processor.process(_response(tmp_path, [{"id": "available"}, {"id": None}]))
        assert str(in_response.value) == str(standalone.value)
    assert split_count[invalid] == before + 2


def test_only_successful_tokens_are_retained_without_mutable_containers(split_count: Counter[str]) -> None:
    tokenize = extractors._response_path_tokenizer()
    valid = "$.rows[0:2]"
    first = tokenize(valid)
    assert isinstance(first, tuple) and isinstance(first[-1][1], tuple)
    assert tokenize(valid) is first and split_count[valid] == 1
    invalid = "$.rows[::0]"
    for _ in range(2):
        with pytest.raises(ValueError, match="步长"):
            tokenize(invalid)
    assert split_count[invalid] == 2
