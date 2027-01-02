"""The example rows name fields, not a source, ground truth, or a permitted task."""
from __future__ import annotations

import hashlib
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from omnicrawler.cli import main
from omnicrawler.services.example_recommendation import draft_from_examples
from omnicrawler.services.natural_language_task import compile_natural_language

_URL = "https://example.test/collection"
_METHODS = {"doi": "paper-evidence", "notice_id": "announcement-evidence", "sku": "product-changes"}


@pytest.fixture(autouse=True)
def _local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OMNICRAWL_TEMPLATE_CHECKS_PATH", str(tmp_path / "checks.db"))


def _row(key: str, n: int) -> dict[str, Any]:
    if key == "sku":
        return {"sku": f"s-{n}", "title": f"private-title-{n}", "price": n, "availability": "ready", "noise": "x"}
    value = f"10.1234/private.{n}" if key == "doi" else f"private-notice-{n}"
    return {key: value, "title": f"private-title-{n}", "body": f"note {n}", "pdf_url": f"https://example.test/{n}.pdf"}


def _write(name: str, data: Any) -> None:
    Path(name).write_text(json.dumps(data), encoding="utf8")


def _source(key: str, rows: list[dict[str, Any]]) -> None:
    if key == "sku":
        _write("source", {"items": rows})
    else:
        content = "".join(f'<section class="record"><h1 data-id="{r[key]}">{r["title"]}</h1>'
                          f'<div class="body">{r["body"]}</div><a class="pdf" href="{r["pdf_url"]}">link</a></section>'
                          for r in rows)
        Path("source").write_text("<html><body>" + content + "</body></html>", encoding="utf8")


def _prepare(key: str) -> tuple[str, ...]:
    _write("format.json", [_row(key, i) for i in range(1, 4)])
    held = [_row(key, 21), _row(key, 22)]
    _write("held.json", held)
    _source(key, held)
    return ("--url", _URL, "--json-file" if key == "sku" else "--body-file", "source", "--holdout-rows", "held.json")


def _call(*args: str) -> Any:
    with redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()) as out:
        main(["templates", "recommend", *args])
    assert not any(s in out.getvalue() + err.getvalue() for s in (
        "private-", "example.test", "s-21", "hidden-column", "file:", "format.json", "held.json"))
    return json.loads(out.getvalue())


def _inspect(*args: str) -> dict[str, Any]:
    return _call("--example-rows", "format.json", *args)


def _snap() -> dict[Path, str]:
    return {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path.cwd().rglob("*") if p.is_file()}


@pytest.mark.parametrize("key", list(_METHODS))
def test_no_url_gives_a_hint_not_an_executable_source_or_an_observation(key: str) -> None:
    _prepare(key)
    before = _snap()
    assert _call("--json-file", "format.json") == []
    result = _inspect()
    assert result["status"] == "candidate" and not result["source_verified"]
    assert result["purpose"] == "format_only" and result["example_rows"] == 3
    hint, = result["candidates"]
    assert hint["id"] == "scenarios/" + _METHODS[key] and hint["identity_field"] == key
    assert hint["missing_columns"] == [] and hint["evidence"] == {"status": "not_supplied"}
    assert {c["field"] for c in hint["declared"]} == set(_row(key, 1))
    assert not {"url", "seeds", "task", "config", "plan"}.intersection(result)
    assert _snap() == before


@pytest.mark.parametrize("key", list(_METHODS))
def test_only_different_keys_and_exact_local_rows_can_be_verified(key: str) -> None:
    evidence = _prepare(key)
    before = _snap()
    result = _inspect(*evidence)
    hint, = result["candidates"]
    checked = hint["evidence"]
    assert checked["status"] == "matched_local_processor" and checked["rows"] == 2
    assert set(checked["fields"]) == set(_row(key, 1))
    assert checked["fixture_sha256"] == hashlib.sha256(Path("source").read_bytes()).hexdigest()
    assert len(checked["template_sha256"]) == 64
    assert not result["source_verified"] and _snap() == before and not Path("checks.db").exists()


def test_unmatched_columns_retain_ordinals_not_private_labels() -> None:
    evidence = _prepare("doi")
    _write("format.json", [{"title": "not a seed", "hidden-column": f"private-{i}", "doi": f"10.1234/check.{i}"}
                           for i in range(1, 4)])
    hint, = _inspect(*evidence)["candidates"]
    assert hint["missing_columns"] == [2]
    assert hint["declared"] == [{"column": 1, "field": "title"}, {"column": 3, "field": "doi"}]
    assert set(hint["evidence"]["fields"]) == {"title", "doi"}


@pytest.mark.parametrize("case", ["title_only", "mixed_keys", "no_key", "duplicate", "case", "url_alias", "empty",
                                   "integer", "placeholder", "leading_zero"])
def test_ambiguous_or_unknown_grain_does_not_become_a_route(case: str) -> None:
    rows = [_row("sku", 1), _row("sku", 2)]
    if case in {"title_only", "no_key"}:
        rows = [{"title": f"private-{i}"} if case == "title_only" else {"unknown": i} for i in (1, 2)]
    if case == "mixed_keys":
        for i, row in enumerate(rows, 1):
            row["doi"] = f"10.1234/private.{i}"
    if case in {"duplicate", "case", "url_alias", "empty", "integer", "placeholder"}:
        rows[1]["sku"] = {"duplicate": "s-1", "case": "S-1", "url_alias": _URL,
                          "empty": "", "integer": 1, "placeholder": "unknown"}[case]
    if case == "leading_zero":
        rows[0]["sku"], rows[1]["sku"] = "001", "1"
    _write("format.json", rows)
    result = _inspect()
    assert result["status"] in {"unknown", "ambiguous_identity"} and not result["candidates"]
    assert not result["source_verified"]


@pytest.mark.parametrize("problem", ["overlap", "case_alias", "same_file", "missing", "swapped", "extra",
                                     "duplicate", "null_row", "wrong_type", "same_numeric_bool", "empty", "same_name",
                                     "wrong_mode", "missing_field", "wrong_kind"])
def test_unsupported_holdouts_are_never_marked_as_matches(problem: str) -> None:
    args = _prepare("sku")
    held = [_row("sku", i) for i in (21, 22)]
    rows = [dict(item) for item in held]
    if problem in {"overlap", "case_alias"}:
        rows[1]["sku"] = held[1]["sku"] = "s-1" if problem == "overlap" else "S-1"
    if problem == "same_file":
        args = (*args[:-1], "format.json")
    if problem == "missing":
        rows.pop()
    if problem == "swapped":
        rows.reverse()
    if problem == "extra":
        rows.append(_row("sku", 23))
    if problem == "duplicate":
        rows[1] = dict(rows[0])
        held[1] = dict(held[0])
    if problem == "wrong_type":
        rows[1]["price"] = "22"
    if problem == "same_numeric_bool":
        rows[0]["price"], held[0]["price"] = True, 1
    if problem == "empty":
        rows[1]["title"] = held[1]["title"] = ""
    if problem == "same_name":
        rows[1]["sku"] = "other-subject"
    if problem == "wrong_mode":
        args = (*args[:2], "--body-file", *args[3:])
    if problem == "missing_field":
        rows[0].pop("price")
        held[0].pop("price")
    if problem == "wrong_kind":
        rows[0]["price"] = held[0]["price"] = "not-a-number"
    _write("held.json", held)
    _write("source", {"items": [rows[0], None, rows[1]] if problem == "null_row" else rows})
    before = _snap()
    result = _inspect(*args)
    assert all(item["evidence"]["status"] != "matched_local_processor" for item in result["candidates"])
    assert _snap() == before and not result["source_verified"]


@pytest.mark.parametrize("broken", ["duplicate_key", "mixed", "too_large", "too_many", "empty", "nested", "column_cap",
                                    "non_finite", "missing", "case_collision", "row_shape"])
def test_invalid_input_does_not_echo_values_or_generate_a_plan(broken: str) -> None:
    path = Path("format.json")
    if broken == "duplicate_key":
        path.write_text('[{"private-field": "a", "private-field": "b"},{}]', encoding="utf8")
    elif broken == "too_large":
        path.write_bytes(b" " * (256 * 1024 + 1))
    elif broken != "missing":
        cases = {"too_many": [_row("sku", n) for n in range(51)], "mixed": [True, 1], "empty": [],
                 "nested": [{"sku": {"private-field": True}}] * 2,
                 "column_cap": [{f"key{i}": i for i in range(41)}] * 2,
                 "non_finite": [{"sku": float("nan")}] * 2,
                 "case_collision": [{"sku": "a", "SKU": "b"}] * 2,
                 "row_shape": [{"sku": "a"}, {"sku": "b", "extra": "value"}]}
        _write("format.json", cases[broken])
    before = _snap()
    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err, pytest.raises(SystemExit) as exc:
        main(["templates", "recommend", "--example-rows", "format.json"])
    assert exc.value.code != 0 and _snap() == before
    assert "private-" not in out.getvalue() + err.getvalue() and "format.json" not in out.getvalue() + err.getvalue()


@pytest.mark.parametrize("args", [
    ("--holdout-rows", "held.json"), ("--example-rows", "format.json", "--url", _URL),
    ("--example-rows", "format.json", "--holdout-rows", "held.json"), ("--example-rows", "format.json", "--limit", "0"),
    ("--example-rows", "format.json", "--example-rows", "format.json"),
    ("--example-rows", "format.json", "--header", "X-Test:value"),
    ("--example-rows", "format.json", "--json-file", "source", "--body-file", "source", "--url", _URL,
     "--holdout-rows", "held.json"),
])
def test_ambiguous_cli_combination_is_rejected(args: tuple[str, ...]) -> None:
    _prepare("sku")
    with pytest.raises(SystemExit) as exc:
        _call(*args)
    assert exc.value.code != 0


@pytest.mark.parametrize("prior", ["failed", "passed", "invalid"])
def test_url_failure_is_not_cleared_or_promoted_by_checking_a_local_page(prior: str) -> None:
    from omnicrawler.services.template_verification import verify_fixture
    from omnicrawler.templates.template_catalog import bundled_template_catalog

    args = _prepare("sku")
    if prior == "invalid":
        Path("checks.db").write_bytes(b"not a database")
    else:
        truth = [_row("sku", 21), _row("sku", 22)]
        if prior == "failed":
            truth[0]["price"] = 74
        _write("history.json", truth)
        receipt = verify_fixture(bundled_template_catalog(), "scenarios/product-changes", _URL,
                                 Path("source"), Path("history.json"))
        assert receipt["status"] == prior
    before = _snap()
    result = _inspect(*args)
    assert _snap() == before
    if prior == "passed":
        assert result["candidates"][0]["evidence"]["status"] == "matched_local_processor"
    else:
        assert result["candidates"] == [] and result["status"] == "unknown"
        assert result["reason"] == ("history_unavailable" if prior == "invalid" else "prior_check_not_passed")


def test_no_silent_rebinding_to_a_shadowing_task_or_market_entry() -> None:
    args = _prepare("doi")
    for folder in ("templates", "templates_installed"):
        path = Path(folder)
        path.mkdir()
        (path / "masquerade.yaml").write_text(
            "template:\n  id: scenarios/paper-evidence\n  name: private-shadow\nextract:\n  parser: private-parser",
            encoding="utf8",
        )
    before = _snap()
    result = _inspect(*args)
    assert result["scope"] == "builtin_scenarios"
    assert result["candidates"][0]["evidence"]["status"] == "matched_local_processor"
    assert before == _snap()


@pytest.mark.parametrize("name", ["source", "held.json"])
def test_duplicate_json_key_does_not_create_holdout_evidence(name: str) -> None:
    args = _prepare("sku")
    path = Path(name)
    path.write_text(path.read_text(encoding="utf8").replace('"price": 21', '"price": 0, "price": 21'), encoding="utf8")
    result = _inspect(*args)
    assert result["candidates"][0]["evidence"]["status"] == "not_matched"


@pytest.mark.parametrize("url", ["https://private-user@example.test/", "https://example.test/?name=private-value",
                                 "https://example.test/#private-value", "https://example.test:invalid",
                                 "https://example.test:99999/list", "file:private-fixture"])
def test_ambiguous_origin_labels_are_not_echoed_or_contacted(url: str) -> None:
    args = _prepare("doi")
    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err, pytest.raises(SystemExit) as exc:
        main(["templates", "recommend", "--example-rows", "format.json", "--url", url, *args[2:]])
    assert exc.value.code != 0
    assert "private-" not in out.getvalue() + err.getvalue()


@pytest.mark.parametrize("key", ["doi", "sku"])
def test_unknown_field_key_is_not_copied_into_logs_or_recommendations(key: str, caplog: Any) -> None:
    args = _prepare(key)
    _write("format.json", [{**_row(key, i), "hidden-column": "private-candidate"} for i in range(1, 4)])
    before = _snap()
    result = _inspect(*args)
    assert result["candidates"][0]["missing_columns"] == [len(_row(key, 1)) + 1]
    assert "hidden-column" not in caplog.text and "private-" not in caplog.text
    assert _snap() == before


@pytest.mark.parametrize(("key", "flag", "earlier"), [
    ("sku", "--json-file", "other-source"), ("doi", "--body-file", "other-source"),
    ("sku", "--url", "https://elsewhere.test/not-the-source"),
])
def test_explicit_examples_do_not_silently_use_last_conflicting_input(
    key: str, flag: str, earlier: str,
) -> None:
    evidence = _prepare(key)
    Path("other-source").write_text("[]", encoding="utf8")
    before = _snap()
    with pytest.raises(SystemExit) as exc:
        _inspect(flag, earlier, *evidence)
    assert exc.value.code != 0 and _snap() == before


def test_plain_recommend_still_uses_the_last_input() -> None:
    _prepare("sku")
    assert _call("--json-file", "missing-file", "--json-file", "source") == _call("--json-file", "source")


def _sample_rows() -> list[dict[str, Any]]:
    return [
        {"sku": "S1", "title": "One", "price": "10", "stock": "yes"},
        {"sku": "S2", "title": "Two", "price": "20", "stock": "no"},
        {"sku": "S3", "title": "Three", "price": "30", "stock": "yes"},
    ]


def test_draft_from_examples_uses_own_request_and_exposes_template_gaps(tmp_path: Path) -> None:
    _write("sample-rows.json", _sample_rows())
    out = tmp_path / "draft.yaml"
    request = ("抓取 https://example.test/api 的 sku、title、price、stock，按 sku 去重，最多 1 页，"
               "按 price 从低到高排序，输出 CSV 和 XLSX")
    report = draft_from_examples("sample-rows.json", request=request, draft_out=str(out),
                                 task_name="sample-task", workspace=str(tmp_path / "work"))
    assert report["status"] == "draft" and report["candidate"] == "scenarios/product-changes"
    assert set(report["fields"]) == {"sku", "title", "price", "stock"}
    assert report["dedup"] == ["sku"] and report["pages"] == 1
    assert report["outputs"] == {"jsonl": False, "csv": True, "xlsx": True}
    pending = {(item["kind"], item["detail"]) for item in report["pending"]}
    assert ("template_field_missing_from_sample", "availability") in pending
    assert ("template_field_missing_from_sample", "noise") in pending
    assert any("--sort" in warning for warning in report["warnings"])
    data = yaml.safe_load(out.read_text(encoding="utf8"))
    assert set(data["extract"]["fields"]) == {"sku", "title", "price", "stock"}
    assert not {"availability", "noise"} & set(data["extract"]["fields"])
    assert data["extract"]["deduplicate_by"] == ["sku"]
    assert data["crawl"]["max_pages"] == 1
    assert data["source"]["seeds"] == ["https://example.test/api"]
    assert data["task"]["goal_warnings"] == report["warnings"]
    assert data["project"]["task_id"] == "sample-task" and data["project"]["workspace"] == str(tmp_path / "work")


def test_draft_warnings_are_compiled_from_its_own_request_not_a_url_draft(tmp_path: Path) -> None:
    _write("sample-rows.json", _sample_rows())
    url_draft = compile_natural_language("抓取 https://example.test/list 的 sku、title、price、stock，输出 CSV")
    sentinel = replace(url_draft, task=replace(url_draft.task, warnings=("SENTINEL_FILE_URL_WARNING",)))
    assert "SENTINEL_FILE_URL_WARNING" in sentinel.task.warnings  # the URL draft is a different object
    request = ("抓取 https://example.test/api 的 sku、title、price、stock，按 sku 去重，最多 1 页，"
               "按 price 从低到高排序，输出 CSV 和 XLSX")
    report = draft_from_examples("sample-rows.json", request=request, draft_out=str(tmp_path / "draft.yaml"))
    text = " ".join(report["warnings"])
    assert "SENTINEL_FILE_URL_WARNING" not in text and "--sort" in text and "待补" in text


def test_draft_pending_reports_missing_requested_fields_and_never_fabricates(tmp_path: Path) -> None:
    _write("sample-rows.json", _sample_rows())
    no_request = draft_from_examples("sample-rows.json", draft_out=str(tmp_path / "no-request.yaml"))
    assert no_request["status"] == "pending"
    kinds = {item["kind"] for item in no_request["pending"]}
    assert {"request_missing", "source_url_missing", "template_field_missing_from_sample"} <= kinds
    data = yaml.safe_load((tmp_path / "no-request.yaml").read_text(encoding="utf8"))
    assert set(data["extract"]["fields"]) == {"sku", "title", "price", "stock"}
    assert not {"availability", "noise"} & set(data["extract"]["fields"])
    assert not data["extract"].get("deduplicate_by") and data["source"]["seeds"] == []
    small = [{k: v for k, v in row.items() if k != "price"} for row in _sample_rows()]
    _write("small-rows.json", small)
    request = "抓取 https://example.test/api 的 sku、title、price、stock，按 sku 去重，输出 CSV"
    missing = draft_from_examples("small-rows.json", request=request, draft_out=str(tmp_path / "missing.yaml"))
    kinds = {item["kind"] for item in missing["pending"]}
    assert "requested_field_missing_from_sample" in kinds
    detail = {item["detail"] for item in missing["pending"] if item["kind"] == "requested_field_missing_from_sample"}
    assert detail == {"price"}
    data = yaml.safe_load((tmp_path / "missing.yaml").read_text(encoding="utf8"))
    assert "price" not in data["extract"]["fields"]
    assert {"sku", "title", "stock"} <= set(data["extract"]["fields"])
    request2 = "抓取 https://example.test/api 的 sku、title、price，按 sku 去重，输出 CSV"
    extra = draft_from_examples("sample-rows.json", request=request2, draft_out=str(tmp_path / "extra.yaml"))
    kinds2 = {item["kind"] for item in extra["pending"]}
    assert "sample_column_not_requested" in kinds2
    data2 = yaml.safe_load((tmp_path / "extra.yaml").read_text(encoding="utf8"))
    assert data2["extract"]["fields"]["stock"]["required"] is False


def test_cli_recommend_draft_out_writes_yaml_and_reports_pending(tmp_path: Path) -> None:
    _write("sample-rows.json", _sample_rows())
    request = ("抓取 https://example.test/api 的 sku、title、price、stock，按 sku 去重，最多 1 页，"
               "按 price 从低到高排序，输出 CSV 和 XLSX")
    payload = _call("--example-rows", "sample-rows.json", "--request", request,
                    "--draft-out", "draft.yaml", "--name", "cli-sample", "--workspace", "cli-work")
    assert payload["status"] == "draft" and payload["candidate"] == "scenarios/product-changes"
    assert set(payload["fields"]) == {"sku", "title", "price", "stock"}
    assert any(item["kind"] == "template_field_missing_from_sample" for item in payload["pending"])
    data = yaml.safe_load((tmp_path / "draft.yaml").read_text(encoding="utf8"))
    assert data["project"]["task_id"] == "cli-sample" and data["project"]["workspace"] == "cli-work"
    assert data["extract"]["deduplicate_by"] == ["sku"]
