"""Offline service / CLI tests. Synthetic declarations are not evidence of a human correction."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnicrawler.cli import main
from omnicrawler.services import repair_workflow as workflow
from omnicrawler.services.ai_providers import OpenAICompatibleProvider

_RIGHT = "22/07/2031 14:00:00 (UTC+02:00)"
_WRONG = "12/07/2031 14:00:00 (UTC+02:00)"
_OLD = "p:last-child > time"
_NEW = "time.reception-des-offres"


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _sample(name, date, contrast="", *, training=False):
    # Independent golden projection (not produced by the implementation under test).
    dom = (
        '<div class="lot"><p class="has-offset">Date limite de réception des offres : '
        f'<time class="reception-des-offres">{date}</time></p>'
    )
    if contrast:
        dom += (
            '<p class="has-offset">Date limite de demande d’informations complémentaires : '
            f'<time class="demande-dinformations-complementaires">{contrast}</time></p>'
        )
    row = {"sample_id": name, "url": "https://samples.invalid/private/" + name, "html": dom + "</div>"}
    if not training:
        row["expected"] = [{"deadline": date}]
    return row


def _inputs(tmp_path):
    settings = {
        "base_url": "https://budget-test.invalid/",
        "model": "fixture-only",
        "pricing": {
            "input_per_million": 3,
            "output_per_million": 12,
            "cached_input_per_million": 1,
            "cache_write_per_million": 6,
            "currency": "USD",
        },
    }
    (tmp_path / "work").mkdir()
    _write(tmp_path / "work/ai_config.json", {"privacy": {"allow_page_text": True}})
    config = _write(
        tmp_path / "task.json",
        {
            "project": {"name": "private_task", "workspace": "work"},
            "source": {"kind": "static_html", "seeds": ["https://samples.invalid/representation"]},
            "extract": {"mode": "html", "item_selector": ".lot", "fields": {"deadline": {"selector": _OLD}}},
            "ai": {
                "mode": "local",
                "privacy": {"allow_page_text": True},
                "default_provider": "unit",
                "providers": {"unit": settings},
                "budget": {"max_cost": 0.1},
            },
            "custom": {"private": "never-send-config"},
        },
    )
    evidence = _write(
        tmp_path / "evidence.json",
        {
            "format": 1,
            "training": _sample("training-id", _RIGHT, _WRONG, training=True),
            "current": [
                _sample("sealed-local", "09/02/2032 10:00:00 (UTC+02:00)", "01/02/2032 10:00:00 (UTC+02:00)")
            ],
            "historical": [_sample("accepted-local", "01/01/2030 08:00:00 (UTC+00:00)")],
        },
    )
    return {"config_path": config, "evidence": evidence}, settings


@pytest.fixture
def task(tmp_path, monkeypatch):
    kw, settings = _inputs(tmp_path)
    stub = OpenAICompatibleProvider("unit", settings)
    stub.checks, stub.messages, stub.built, stub.selector = [], [], [], _NEW

    def generate(messages):
        stub.messages.append(messages)
        # Synthetic receipt, not a network call. test_deadline_wire exercises the actual provider.
        return SimpleNamespace(
            text=json.dumps({"rule_type": "css", "selector": stub.selector}),
            accounting={
                "logical_requests": 1,
                "network_attempts": 1,
                "unknown_usage_attempts": 0,
                "unknown_cost_attempts": 0,
                "private": "never-send-result",
            },
        )

    stub.generate = generate
    stub.check_content_allowed = lambda *args: stub.checks.append(args)

    def build(*args, **kwargs):
        stub.built.append(True)
        return stub

    monkeypatch.setattr(workflow, "build_provider", build)
    return kw, stub


def _annotation(kw, **edits):
    draft = workflow.execute("preview", **kw, deadline_annotation="")["annotation"]
    assert draft["observed_value"] == _WRONG and not draft["approved_for_model"]
    assert draft["correct_value"] is draft["operator_role"] is None
    # Fictional operator and label exclusively for the in-memory test.
    draft.update(
        operator_role="independent_human",
        operator_ref="synthetic_test_only",
        public_training_dates=True,
        approved_for_model=True,
        confirmed_utc="2020-03-07T01:02:03Z",
        correct_value=_RIGHT,
    )
    return _write(kw["config_path"].with_name("operator.json"), {**draft, **edits})


def test_real_cli_dry_by_default_then_explicit_preview_and_replay(task, capsys):
    kw, stub = task
    config, evidence = kw["config_path"], kw["evidence"]
    args = ["-c", str(config), "--evidence", str(evidence)]
    before = config.read_bytes(), evidence.read_bytes()

    def cli(action, *extra):
        main(["repair", action, *args, *extra])
        return json.loads(capsys.readouterr().out)

    assert cli("preview", "--review-deadline")["status"] == "awaiting_annotation"
    annotation = _annotation(kw)
    saved = annotation.read_bytes()
    dry = cli("preview", "--review-deadline", str(annotation))
    assert (
        dry["status"] == "annotation_checked"
        and dry["model_called"] is False
        and dry["identity_verified"] is False
    )
    assert not stub.built and not stub.messages
    # Legacy path still detects no missing fields. It cannot relabel this as a missing-value failure.
    assert cli("preview", "--generate")["candidates"] == [] and not stub.messages
    old_report = config.parent / "work/repair-preview.json"
    previous = old_report.read_bytes()
    report = cli("preview", "--review-deadline", str(annotation), "--generate")
    assert report["status"] == "preview" and report["deadline_review"]["provider_counts"] == {
        "logical_requests": 1,
        "network_attempts": 1,
        "unknown_usage_attempts": 0,
        "unknown_cost_attempts": 0,
    }
    assert old_report.read_bytes() == previous and report["report"] != str(old_report)
    assert len(stub.messages) == 1 and stub.budget.maximum_requests == 1
    assert [item[0] for item in stub.checks] == ["allow_page_text"] * 2
    prompt = stub.messages[0][0]["content"]
    assert _RIGHT in prompt and _WRONG in prompt and "UNTRUSTED" in prompt
    for value in (
        "2032",
        "2030",
        "training-id",
        "history",
        "samples.invalid",
        "never-send-config",
        "sealed-local",
        "accepted-local",
        "synthetic_test_only",
        "private_task",
        "matching_dom_clues",
    ):
        assert value not in prompt
    assert "never-send-result" not in json.dumps(report) and "synthetic_test_only" not in json.dumps(report)
    (row,) = report["candidates"]
    candidate, comparison = row["candidate"], row["comparison"]
    assert candidate["old_rule"] == _OLD and candidate["new_rule"] == _NEW and candidate["origin"] == "llm"
    assert comparison["old_quality"] == 0 and comparison["new_quality"] == 1
    assert comparison["improves_safely"] and comparison["historical_compatible"]
    replay = cli("replay", "--from-preview", report["report"], "--candidate-id", candidate["candidate_id"])
    assert replay["comparison"] == comparison and not replay["applied"] and not replay["model_called"]
    assert len(stub.messages) == 1 and (config.read_bytes(), evidence.read_bytes()) == before
    assert annotation.read_bytes() == saved and not (config.parent / "work/.repair-active.json").exists()


@pytest.mark.parametrize("role", ["independent_human", "independent_subagent"])
def test_independent_role_label_is_explicit_in_checked_annotation(task, role):
    kw, _stub = task
    note = _annotation(kw, operator_role=role)
    result = workflow.execute("preview", **kw, deadline_annotation=str(note))
    assert result["status"] == "annotation_checked" and result["approved_for_model"] is True


@pytest.mark.parametrize(
    "bad",
    [
        {"role": "current"},
        {"field": "other"},
        {"observed_value": ""},
        {"observed_value": _RIGHT},
        {"correct_value": _WRONG},
        {"correct_value": None},
        {"sample_sha256": "0" * 64},
        {"old_rule": "time"},
        {"operator_role": "auto"},
        {"operator_ref": ""},
        {"confirmed_utc": "invalid"},
        {"public_training_dates": False},
        {"approved_for_model": False},
        {"approved_for_model": 1},
        {"extra": "data"},
        {"binding": {}},
    ],
)
def test_correction_failures_do_not_create_provider(task, bad):
    kw, stub = task
    annotation = _annotation(kw, **bad)
    with pytest.raises(ValueError):
        workflow.execute("preview", **kw, deadline_annotation=str(annotation), generate=True)
    assert not stub.built and not stub.messages


@pytest.mark.parametrize(
    "change",
    [
        "another-task",
        "holdout",
        "history",
        "url",
        "config",
        "wrong-date",
        "extra-markup",
        "competing-label",
        "repeated-key",
        "extra-field",
        "invalid-selection",
        "missing-label",
    ],
)
def test_stale_wrong_or_noncanonical_sources_rejected_before_provider(task, change):
    kw, stub = task
    annotation = _annotation(kw)
    config, evidence = kw["config_path"], kw["evidence"]
    cfg, ev = json.loads(config.read_bytes()), json.loads(evidence.read_bytes())
    if change == "another-task":
        kw["config_path"] = _write(config.with_name("second.json"), cfg)
    elif change == "holdout":
        ev["current"][0]["html"] += " "
    elif change == "history":
        ev["historical"][0]["expected"] = [{"deadline": _WRONG}]
    elif change == "url":
        ev["training"]["url"] += "/swapped"
    elif change == "config":
        cfg["project"]["name"] = "swapped"
    elif change == "wrong-date":
        ev["training"]["html"] = ev["training"]["html"].replace(_RIGHT, _WRONG)
    elif change == "extra-markup":
        ev["training"]["html"] += "<!--private-->"
    elif change == "competing-label":
        ev["training"]["expected"] = [{"deadline": _WRONG}]
    elif change == "repeated-key":
        annotation.write_bytes(b'{"field":"deadline",' + annotation.read_bytes()[1:])
    elif change == "extra-field":
        cfg["extract"]["fields"]["second"] = {"selector": ".private"}
    elif change == "missing-label":
        ev["current"][0]["expected"] = []
    else:
        cfg["extract"]["fields"]["deadline"] = {"selector": "time.private"}
    _write(config, cfg)
    _write(evidence, ev)
    with pytest.raises(ValueError):
        workflow.execute("preview", **kw, deadline_annotation=str(annotation), generate=True)
    assert not stub.built and not stub.messages


@pytest.mark.parametrize(
    "options",
    [
        {"action": "apply"},
        {"action": "observe"},
        {"action": "rollback"},
        {"action": "replay"},
        {"action": "preview", "max_rounds": 2},
        {"action": "preview", "candidate_path": "other.json"},
        {"action": "preview", "preview_path": "other.json"},
    ],
)
def test_review_is_never_an_application_or_mixed_source(task, options):
    kw, stub = task
    path = _annotation(kw)
    with pytest.raises(ValueError):
        workflow.execute(**options, **kw, deadline_annotation=str(path), generate=True)
    assert not stub.built and not stub.messages


@pytest.mark.parametrize(
    "rule", ["time", "time.demande-dinformations-complementaires", "p:first-child > time", ".unknown"]
)
def test_incorrect_ambiguous_or_unsupported_reply_not_accepted(task, rule):
    kw, stub = task
    stub.selector = rule
    report = workflow.execute("preview", **kw, deadline_annotation=str(_annotation(kw)), generate=True)
    assert not report["candidates"] and len(stub.messages) == 1


def test_privacy_and_disabled_mode_still_block(task):
    kw, stub = task
    path = _annotation(kw)

    def block(*args):
        raise ValueError("privacy refused")

    stub.check_content_allowed = block
    with pytest.raises(ValueError, match="未授权"):
        workflow.execute("preview", **kw, deadline_annotation=str(path), generate=True)
    config = kw["config_path"]
    cfg = json.loads(config.read_bytes())
    cfg["ai"]["mode"] = "disabled"
    _write(config, cfg)
    with pytest.raises(ValueError, match="AI 未启用"):
        workflow.execute("preview", **kw, deadline_annotation=str(_annotation(kw)), generate=True)
    assert len(stub.built) == 1 and not stub.messages


@pytest.mark.parametrize(
    "kind", ["reused", "unlabeled", "role", "duplicate", "unknown", "blank", "bad-clock"]
)
def test_bad_bundle_rejected_even_before_drafting(task, kind):
    kw, stub = task
    ev = json.loads(kw["evidence"].read_bytes())
    t = ev["training"]
    if kind == "reused":
        ev["current"][0]["html"] = t["html"]
    elif kind == "unlabeled":
        ev["current"][0].pop("expected")
    elif kind == "role":
        t["role"] = "current"
    elif kind == "unknown":
        t["html"] += "<p>not approved</p>"
    elif kind == "blank":
        ev["historical"][0]["expected"] = [{"deadline": " "}]
    elif kind == "bad-clock":
        t["html"] = t["html"].replace(_WRONG, "22/07/2031 15:00:00 (UTC+02:00)")
    _write(kw["evidence"], ev)
    if kind == "duplicate":
        p = kw["evidence"]
        p.write_bytes(b'{"format":1,' + p.read_bytes()[1:])
    with pytest.raises(ValueError):
        workflow.execute("preview", **kw, deadline_annotation="")
    assert not stub.built


def test_missing_model_permission_or_request_is_never_implicit(task):
    kw, stub = task
    note = _annotation(kw, approved_for_model=False)
    assert workflow.execute("preview", **kw, deadline_annotation=str(note))["approved_for_model"] is False
    with pytest.raises(ValueError):
        workflow.execute("preview", **kw, deadline_annotation="", generate=True)
    with pytest.raises(ValueError):
        workflow.execute("preview", **kw, deadline_annotation=str(note), generate=True)
    assert not stub.built and not stub.messages


def test_words_budget_and_remote_errors_never_claim_success(task, caplog):
    kw, stub = task
    cfg = json.loads(kw["config_path"].read_bytes())
    cfg["ai"]["budget"]["maximum_input_characters"] = 10
    _write(kw["config_path"], cfg)
    with pytest.raises(ValueError, match="字符预算"):
        workflow.execute("preview", **kw, deadline_annotation=str(_annotation(kw)), generate=True)
    assert not stub.messages
    del cfg["ai"]["budget"]["maximum_input_characters"]
    _write(kw["config_path"], cfg)

    def fail(messages):
        stub.messages.append(messages)
        raise RuntimeError("private-transport-detail")

    stub.generate = fail
    report = workflow.execute("preview", **kw, deadline_annotation=str(_annotation(kw)), generate=True)
    assert (
        len(stub.messages) == 1
        and not report["candidates"]
        and report["deadline_review"]["provider_counts"] is None
    )
    assert "private-transport-detail" not in caplog.text


def test_broken_history_keeps_candidate_out_of_delivery(task):
    from omnicrawler.services.tender_review import _rule

    kw, stub = task
    ev = json.loads(kw["evidence"].read_bytes())
    ev["historical"][0]["html"] = ev["historical"][0]["html"].replace("reception-des-offres", "old-only")
    _write(kw["evidence"], ev)
    out = workflow.execute("preview", **kw, deadline_annotation=str(_annotation(kw)), generate=True)
    (row,) = out["candidates"]
    assert row["comparison"]["new_quality"] == 1.0 and not row["comparison"]["historical_compatible"]
    assert not row["comparison"]["improves_safely"]
    task_root = kw["config_path"].parent
    with pytest.raises(ValueError):
        _rule(
            task_root,
            {
                "preview": str(Path(out["report"]).relative_to(task_root)),
                "candidate_id": row["candidate"]["candidate_id"],
            },
        )


def test_preview_admitted_by_real_tender_cli_and_matches_manual(task, capsys):
    import hashlib

    from tests.integration.test_dila_tender_review import _task

    kw, stub = task
    root = kw["config_path"].parent
    out = workflow.execute("preview", **kw, deadline_annotation=str(_annotation(kw)), generate=True)
    report = Path(out["report"])
    assert hashlib.sha256(report.read_bytes()).hexdigest() in report.name
    stamp = (report.read_bytes(), report.stat().st_mtime_ns)
    rule = {
        "preview": str(report.relative_to(root)),
        "candidate_id": out["candidates"][0]["candidate"]["candidate_id"],
    }
    manual = _task(root)
    generated = _write(root / "generated.json", {**json.loads(manual.read_bytes()), "rule": rule})

    def read(path):
        main(["delivery", "tender-review", str(path)])
        return json.loads(capsys.readouterr().out)

    a, b = read(manual), read(generated)
    assert b["status"] == "ready_for_review" and b["affected_lots"] == ["LOT-0002"]
    assert a["notices"] == b["notices"]
    assert stamp == (report.read_bytes(), report.stat().st_mtime_ns)
    assert len(stub.messages) == 1
