from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.quality.auto_apply import AutoApplyPolicy, AutomationTier, classify_tier
from omnicrawler.quality.shadow_repair import ShadowComparison, candidate_rule
from omnicrawler.services import repair_workflow as workflow


def _fixture(tmp_path, count=1):
    config = tmp_path / "task.yaml"
    config.write_text("project: {name: repair, workspace: work}\nsource: {kind: static_html, seeds: [https://example.test/]}\nextract: {item_selector: .card, fields: {title: {selector: .old}}}\nai: {mode: local, privacy: {allow_page_text: true}}\ncustom: {preserved: true}\n", encoding="utf-8")
    candidate = tmp_path / "candidate.json"
    candidate.write_text(json.dumps({"field": "title", "new_rule": ".new", "confidence": 1}), encoding="utf-8")

    def sample(identity, classes):
        return {"sample_id": identity, "url": "https://example.test/",
                "html": f"<!--{identity}-->" + "".join(f'<div class="card"><b class="{classes}">Title {i}</b></div>' for i in range(count)),
                "expected": [{"title": f"Title {i}"} for i in range(count)]}

    bundle = {"format": 1, "training": sample("training", "new"),
              "current": [sample("held-out", "new")], "historical": [sample("history", "old new")]}
    evidence = tmp_path / "evidence.json"
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    return config, candidate, evidence, bundle


def test_cli_production_preview_apply_and_rollback_preserve_unknown_fields(tmp_path, capsys):
    from omnicrawler.cli import main

    config, candidate, evidence, _bundle = _fixture(tmp_path)
    before = config.read_bytes()
    main(["repair", "preview", "-c", str(config), "--evidence", str(evidence), "--candidate", str(candidate)])
    report = json.loads(capsys.readouterr().out)
    assert report["candidates"][0]["comparison"]["historical_compatible"]
    assert report["candidates"][0]["comparison"]["new_quality"] > report["candidates"][0]["comparison"]["old_quality"]
    assert config.read_bytes() == before
    result = workflow.execute("apply", config_path=config, evidence=evidence, candidate_path=candidate)
    assert result["status"] == "applied" and result["tier"] == 1
    assert yaml.safe_load(config.read_text(encoding="utf-8"))["custom"] == {"preserved": True}
    assert load_config(config).section("extract")["fields"]["title"]["selector"] == ".new"
    assert workflow.execute("rollback", config_path=config)["status"] == "rolled_back"
    assert config.read_bytes() == before
    assert workflow.execute("rollback", config_path=config)["status"] == "no_active_repair"


def test_history_regression_cannot_modify_active_task(tmp_path):
    config, candidate, evidence, bundle = _fixture(tmp_path)
    before = config.read_bytes()
    bundle["historical"][0]["html"] = bundle["historical"][0]["html"].replace('class="old new"', 'class="old"')
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    result = workflow.execute("apply", config_path=config, evidence=evidence, candidate_path=candidate)
    assert result["status"] == "evidence_rejected"
    assert config.read_bytes() == before


def test_reusing_training_page_as_holdout_is_rejected(tmp_path):
    config, candidate, evidence, bundle = _fixture(tmp_path)
    bundle["current"][0]["html"] = bundle["training"]["html"]
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    with pytest.raises(ValueError, match="独立"):
        workflow.execute("apply", config_path=config, evidence=evidence, candidate_path=candidate)


def test_llm_application_observes_across_runs_and_rolls_back_regression(tmp_path, monkeypatch):
    config, _candidate_path, evidence, bundle = _fixture(tmp_path, count=14)
    before = config.read_bytes()
    bundle["training"]["html"] += "<p>TRAIN-ONLY-TEXT</p>"
    bundle["current"][0]["html"] += "<p>HELD-OUT-PRIVATE</p>"
    bundle["historical"][0]["html"] += "<p>HISTORY-PRIVATE</p>"
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    calls = []
    provider = SimpleNamespace(check_content_allowed=lambda *_: None)
    def generate(messages):
        calls.append(messages)
        provider.budget.consume(tokens=20, cost=0)
        assert "TRAIN-ONLY-TEXT" in str(messages)
        assert "HELD-OUT-PRIVATE" not in str(messages) and "HISTORY-PRIVATE" not in str(messages)
        return SimpleNamespace(text=json.dumps({"rule_type": "css", "selector": ".new"}))
    provider.generate = generate
    monkeypatch.setattr(workflow, "build_provider", lambda *args, **kwargs: provider)
    assert workflow.execute("apply", config_path=config, evidence=evidence, generate=True)["tier"] == 2
    assert len(calls) == 1 and provider.budget.maximum_requests == 1
    repeated = workflow.execute("observe", config_path=config, evidence=evidence)
    assert repeated["observations"][0]["observation_rounds"] == 0
    for index in range(3):
        bundle["current"][0]["html"] += f"<!--fresh snapshot {index}-->"
        evidence.write_text(json.dumps(bundle), encoding="utf-8")
        assert workflow.execute("observe", config_path=config, evidence=evidence)["status"] == ("stable" if index == 2 else "observing")
    assert load_config(config).raw["_repair"]["status"] == "stable"
    bundle["current"][0]["html"] = bundle["current"][0]["html"].replace('class="new"', 'class="missing"')
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    assert workflow.execute("observe", config_path=config, evidence=evidence)["status"] == "observing"
    repeated = workflow.execute("observe", config_path=config, evidence=evidence)
    assert repeated["observations"][0]["regression_count"] == 1
    bundle["current"][0]["html"] += "<!--new failure snapshot-->"
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    assert workflow.execute("observe", config_path=config, evidence=evidence)["status"] == "rolled_back"
    assert config.read_bytes() == before


def test_interrupted_publication_is_recoverable_and_manual_edits_are_not_overwritten(tmp_path, monkeypatch):
    config, candidate, evidence, _bundle = _fixture(tmp_path)
    before = config.read_bytes()
    monkeypatch.setattr(workflow, "_publish", lambda *args: (_ for _ in ()).throw(OSError("injected disk failure")))
    with pytest.raises(OSError, match="injected"):
        workflow.execute("apply", config_path=config, evidence=evidence, candidate_path=candidate)
    with pytest.raises(ValueError, match="未完整提交"):
        workflow.execute("apply", config_path=config, evidence=evidence, candidate_path=candidate)
    config.write_bytes(before + b"crawl: {max_pages: 2}\n")
    with pytest.raises(ValueError, match="不能自动覆盖"):
        workflow.execute("rollback", config_path=config)
    config.write_bytes(before)
    assert workflow.execute("rollback", config_path=config)["status"] == "rolled_back"


@pytest.mark.parametrize("drift", [False, True])
def test_unfinished_rollback_exact_snapshot_only_reports_without_opening_store(tmp_path, monkeypatch, drift):
    config, proposal, evidence, _ = _fixture(tmp_path)
    before = config.read_bytes()
    workflow.execute("apply", config_path=config, candidate_path=proposal, evidence=evidence)
    active = load_config(config).workspace / ".repair-active.json"
    pending = active.read_bytes()
    obs = active.with_name("observation.sqlite3")
    candidate = workflow.RepairCandidate(**json.loads(pending)["candidate"])
    with workflow.ObservationStore(obs) as store:
        store.record_application(candidate, tier_value=2, baseline_quality=.25, rollback_config_sha256=None)
    config.write_bytes(before)
    initial = obs.read_bytes()
    modified = before + b"\n# external edit during diagnostic\n"
    original_history_payload = workflow._history_payload

    def drift_during_check(*args):
        result = original_history_payload(*args)
        config.write_bytes(modified)
        return result

    def forbidden(*_):
        pytest.fail("diagnostic must not instantiate the observation store or write its receipt")
    monkeypatch.setattr(workflow, "ObservationStore", forbidden)
    monkeypatch.setattr(workflow, "atomic_write", forbidden)
    if drift:
        monkeypatch.setattr(workflow, "_history_payload", drift_during_check)
    else:
        with pytest.raises(ValueError, match="回滚尚未收尾"):
            workflow.execute("rollback", config_path=config)
    with pytest.raises(ValueError, match="核对期间配置已变化" if drift else "回滚尚未收尾"):
        workflow.execute("rollback", config_path=config)
    assert config.read_bytes() == (modified if drift else before)
    assert active.read_bytes() == pending and obs.read_bytes() == initial


def test_disabling_llm_blocks_persisted_stable_llm_candidate():
    candidate = replace(candidate_rule("title", "css", "old", "new", ("one",)), origin="llm", observation_rounds=9)
    comparison = ShadowComparison(1, 1, .1, .9, 0, True)
    assert classify_tier(candidate, comparison, AutoApplyPolicy(llm_enabled=False)) is AutomationTier.L0


def test_stable_repair_can_close_and_next_rollback_keeps_it(tmp_path, monkeypatch, capsys):
    import hashlib

    from omnicrawler.cli import main

    config, candidate, evidence, bundle = _fixture(tmp_path, count=14)
    provider = SimpleNamespace(
        check_content_allowed=lambda *_: None,
        generate=lambda _: SimpleNamespace(text='{"rule_type":"css","selector":".new"}'),
    )
    monkeypatch.setattr(workflow, "build_provider", lambda *args, **kwargs: provider)
    assert workflow.execute("apply", config_path=config, evidence=evidence, generate=True)["tier"] == 2
    with pytest.raises(ValueError, match="已稳定"):
        workflow.execute("close", config_path=config)
    for index in range(3):
        bundle["current"][0]["html"] += f"<!--close observation {index}-->"
        evidence.write_text(json.dumps(bundle), encoding="utf-8")
        result = workflow.execute("observe", config_path=config, evidence=evidence)
    assert result["status"] == "stable"
    stable_config = config.read_bytes()
    config.write_bytes(stable_config + b"crawl: {max_pages: 7}\n")
    with pytest.raises(ValueError, match="已被编辑"):
        workflow.execute("close", config_path=config)
    config.write_bytes(stable_config)
    main(["repair", "close", "-c", str(config)])
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "closed" and config.read_bytes() == stable_config
    assert workflow.execute("close", config_path=config)["status"] == "already_closed"
    assert workflow.execute("rollback", config_path=config)["status"] == "no_active_repair"
    archive = tmp_path / "work/.repair-history" / f"{receipt['archive_sha256']}.json"
    data = archive.read_bytes()
    assert hashlib.sha256(data).hexdigest() == receipt["archive_sha256"]
    assert json.loads(data)["observations"][0]["observation_rounds"] == 3

    candidate.write_text('{"field":"title","new_rule":".later"}', encoding="utf-8")
    for item in (bundle["training"], *bundle["current"]):
        item["html"] = item["html"].replace('class="new"', 'class="later"')
    bundle["historical"][0]["html"] = bundle["historical"][0]["html"].replace('class="old new"', 'class="new later"')
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    applied = workflow.execute("apply", config_path=config, evidence=evidence, candidate_path=candidate)
    assert applied["status"] == "applied"
    assert load_config(config).section("extract")["fields"]["title"]["selector"] == ".later"
    assert workflow.execute("rollback", config_path=config)["status"] == "rolled_back"
    assert config.read_bytes() == stable_config and archive.read_bytes() == data


def test_two_approved_repairs_stack_and_rollback_latest_keeps_first(tmp_path, monkeypatch):
    config, candidate, evidence, bundle = _fixture(tmp_path, count=14)
    original = config.read_bytes()
    first = workflow.execute("apply", config_path=config, evidence=evidence, candidate_path=candidate)
    assert first["status"] == "applied" and first["tier"] == 1
    after_first = config.read_bytes()
    assert load_config(config).section("extract")["fields"]["title"]["selector"] == ".new"
    candidate.write_text(json.dumps({"field": "title", "new_rule": ".fresh", "confidence": 1}), encoding="utf-8")
    for item in (bundle["training"], *bundle["current"]):
        item["html"] = item["html"].replace('class="new"', 'class="fresh"')
    bundle["historical"][0]["html"] = bundle["historical"][0]["html"].replace('class="old new"', 'class="old new fresh"')
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    second = workflow.execute("apply", config_path=config, evidence=evidence, candidate_path=candidate)
    assert second["status"] == "applied"
    assert load_config(config).section("extract")["fields"]["title"]["selector"] == ".fresh"
    after_second = config.read_bytes()
    assert after_second != after_first

    rolled = workflow.execute("rollback", config_path=config)
    assert rolled["status"] == "rolled_back"
    assert rolled.get("restored_candidate_id") == first["candidate_id"]
    assert config.read_bytes() == after_first
    assert load_config(config).section("extract")["fields"]["title"]["selector"] == ".new"
    assert json.loads((tmp_path / "work" / ".repair-active.json").read_text(encoding="utf-8"))["candidate"]["candidate_id"] == first["candidate_id"]

    again = workflow.execute("rollback", config_path=config)
    assert again["status"] == "rolled_back" and again["candidate_id"] == first["candidate_id"]
    assert config.read_bytes() == original
    assert workflow.execute("rollback", config_path=config)["status"] == "no_active_repair"


def test_stability_requires_three_new_consecutive_observations(tmp_path, monkeypatch):
    config, _candidate, evidence, bundle = _fixture(tmp_path, count=14)
    provider = SimpleNamespace(check_content_allowed=lambda *_: None,
                               generate=lambda _: SimpleNamespace(text='{"rule_type":"css","selector":".new"}'))
    monkeypatch.setattr(workflow, "build_provider", lambda *args, **kwargs: provider)
    assert workflow.execute("apply", config_path=config, evidence=evidence, generate=True)["tier"] == 2
    base = bundle["current"][0]["html"]

    def observe(label, *, good=True):
        bundle["current"][0]["html"] = (base if good else base.replace('class="new"', 'class="missing"')) + f"<!--{label}-->"
        evidence.write_text(json.dumps(bundle), encoding="utf-8")
        result = workflow.execute("observe", config_path=config, evidence=evidence)
        return result["status"], result["observations"][0]["verified_streak"]

    assert observe("first") == ("observing", 1)
    assert observe("second") == ("observing", 2)
    assert observe("failed", good=False) == ("observing", 0)
    assert observe("first") == ("observing", 0)  # Non-consecutive replay is not fresh.
    assert observe("third") == ("observing", 1)
    assert observe("fourth") == ("observing", 2)
    assert observe("fifth") == ("stable", 3)
    assert workflow.execute("close", config_path=config)["status"] == "closed"


@pytest.mark.parametrize("label", ["08/08/2025 à 14:00", "投标截止时间 14:00"])
def test_training_selector_uses_utf8_for_fragments_without_meta(label):
    sample = workflow._sample({"sample_id": "selected", "url": "https://example.test/",
        "html": f'<time class="due">{label}</time>', "expected": [{"deadline": label}]})
    assert workflow._training_selector_hints(sample) == {"deadline": ["time.due"]}


def test_training_selector_hint_uses_only_labeled_values_and_small_dom_clues():
    sample = workflow._sample({"sample_id": "selected", "url": "https://example.test/",
        "html": '<h3>Wrong heading</h3><time class="deadline" data-private="not-a-clue">2030-01-12 14:00</time>',
        "expected": [{"deadline": "2030-01-12 14:00", "absent": "not-a-clue"}]})
    assert workflow._training_selector_hints(sample) == {"deadline": [".deadline"]}
    ambiguous = workflow._sample({"sample_id": "mixed", "url": "https://example.test/",
        "html": '<span class="deadline">Unknown</span><time class="deadline">14:00</time>',
        "expected": [{"deadline": "14:00"}]})
    assert workflow._training_selector_hints(ambiguous) == {"deadline": ["time.deadline"]}


def test_replay_without_provider_key(tmp_path, monkeypatch):
    path, _, evidence, _ = _fixture(tmp_path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    provider = {"api_key": "${TEST_REPAIR_KEY}", "model": "test", "base_url": "https://example.test/v1"}
    raw["ai"].update(default_provider="demo", providers={"demo": provider})
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.setenv("TEST_REPAIR_KEY", "fixture-value")
    _fixture_provider(monkeypatch)
    preview = workflow.execute("preview", config_path=path, evidence=evidence, generate=True)
    monkeypatch.delenv("TEST_REPAIR_KEY")
    monkeypatch.setattr(workflow, "build_provider", lambda *a, **kw: pytest.fail("unexpected model access"))

    def replay():
        return workflow.execute(
            "replay", config_path=path, evidence=evidence, preview_path=tmp_path / "work/repair-preview.json",
            candidate_id=preview["candidates"][0]["candidate"]["candidate_id"],
        )

    assert replay()["model_called"] is False
    provider["model"] = "other"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="不一致"):
        replay()


def _fixture_provider(monkeypatch):
    provider = SimpleNamespace(
        check_content_allowed=lambda *_: None,
        generate=lambda _: SimpleNamespace(text='{"rule_type":"css","selector":".new"}'),
    )
    monkeypatch.setattr(workflow, "build_provider", lambda *args, **kwargs: provider)


@pytest.mark.parametrize("defect", ["missing", "ambiguous", "extra", "identity", "dedup"])
def test_generated_holdout_needs_every_labeled_record_and_independent_support(tmp_path, monkeypatch, defect):
    config, _, evidence, bundle = _fixture(tmp_path, count=14)
    _fixture_provider(monkeypatch)
    if defect in {"identity", "dedup"}:
        raw = yaml.safe_load(config.read_text(encoding="utf-8"))
        if defect == "identity":
            raw["updates"] = {"identity_fields": ["title"]}
        else:
            raw["extract"]["deduplicate_by"] = ["title"]
        config.write_text(yaml.safe_dump(raw), encoding="utf-8")
    before = config.read_bytes()
    current = bundle["current"][0]
    last = '<b class="new">Title 13</b>'
    if defect == "missing":
        # Thirteen matches already exceed L2's confidence threshold. The lost
        # fourteenth row must still veto publication and subsequent promotion.
        current["html"] = current["html"].replace(last, "<i>Title 13</i>")
    elif defect == "ambiguous":
        # Identical first match; the scalar field actually matched two nodes.
        current["html"] = current["html"].replace(last, last + "<b class='new'>Different</b>")
    elif defect == "extra":
        current["html"] += f'<div class="card">{last}</div>'
    else:
        current["html"] = current["html"].replace("Title 13", "Title 12")
        current["expected"][-1] = {"title": "Title 12"}
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    result = workflow.execute("apply", config_path=config, evidence=evidence, generate=True)
    assert result["status"] == "evidence_rejected"
    proposal = result["candidates"][0]
    count = 12 if defect in {"identity", "dedup"} else 13
    assert proposal["candidate"]["supporting_samples"] == tuple(f"held-out:{index}" for index in range(count))
    assert proposal["candidate"]["confidence"] == round(count / (count + 2), 3)
    assert proposal["candidate"]["origin"] == "llm"
    assert not proposal["comparison"]["improves_safely"]
    assert proposal["comparison"]["missing_records"] == int(defect == "missing")
    assert proposal["comparison"]["false_matches"] == int(defect == "extra")
    assert proposal["comparison"]["unsupported_records"] == 14 - count - int(defect == "missing")
    assert config.read_bytes() == before
    assert not (tmp_path / "work/.repair-active.json").exists()


def test_missing_row_breaks_generated_rule_observation_streak(tmp_path, monkeypatch):
    config, _, evidence, bundle = _fixture(tmp_path, count=14)
    _fixture_provider(monkeypatch)
    current = bundle["current"][0]
    first = workflow.execute("preview", config_path=config, evidence=evidence, generate=True)["candidates"][0]
    assert first["candidate"]["supporting_samples"] == tuple(f"held-out:{index}" for index in range(14))
    assert first["candidate"]["confidence"] == .875
    assert workflow.execute("apply", config_path=config, evidence=evidence, generate=True)["tier"] == 2
    current["html"] += "<!--new evidence-->"
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    assert workflow.execute("observe", config_path=config, evidence=evidence)["observations"][0]["verified_streak"] == 1
    current["html"] = current["html"].replace('<b class="new">Title 13</b>', "")
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    result = workflow.execute("observe", config_path=config, evidence=evidence)
    assert result["observations"][0]["verified_streak"] == 0
    assert result["observations"][0]["regression_count"] == 1


def test_single_generated_match_still_requires_approval(tmp_path, monkeypatch):
    config, _, evidence, _ = _fixture(tmp_path)
    _fixture_provider(monkeypatch)
    before = config.read_bytes()
    result = workflow.execute("apply", config_path=config, evidence=evidence, generate=True)
    assert result["status"] == "approval_required"
    assert result["candidates"][0]["candidate"]["confidence"] == .333
    assert config.read_bytes() == before


def test_missing_independent_holdout_page_is_not_a_vote(tmp_path, monkeypatch):
    config, _, evidence, bundle = _fixture(tmp_path)
    _fixture_provider(monkeypatch)
    bundle["current"] = [
        {"sample_id": f"page-{i}", "url": f"https://example.test/{i}",
         "html": f'<div class="card"><b class="{css}">Title {i}</b></div>',
         "expected": [{"title": f"Title {i}"}]}
        for i, css in enumerate(["new"] * 13 + ["unseen"])
    ]
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    result = workflow.execute("preview", config_path=config, evidence=evidence, generate=True)["candidates"][0]
    assert result["candidate"]["supporting_samples"] == tuple(f"page-{i}:0" for i in range(13))
    assert result["comparison"]["new_quality"] == 13 / 14
    assert result["comparison"]["false_matches"] == 0
    assert not result["comparison"]["improves_safely"]


def test_disabled_model_keeps_local_approval_and_rollback(tmp_path, monkeypatch):
    config, candidate, evidence, _ = _fixture(tmp_path)
    config.write_bytes(config.read_bytes().replace(b"mode: local", b"mode: disabled"))
    before = config.read_bytes()
    monkeypatch.setattr(workflow, "build_provider", lambda *a, **kw: pytest.fail("unexpected model access"))
    result = workflow.execute("apply", config_path=config, evidence=evidence, candidate_path=candidate)
    assert result["status"] == "applied" and result["tier"] == 1
    assert workflow.execute("rollback", config_path=config)["status"] == "rolled_back"
    assert config.read_bytes() == before


def test_ordered_repetitions_without_declared_identity_are_valid(tmp_path, monkeypatch):
    config, _, evidence, bundle = _fixture(tmp_path, count=14)
    _fixture_provider(monkeypatch)
    current = bundle["current"][0]
    current["html"] = current["html"].replace("Title 13", "Title 12")
    current["expected"][-1] = {"title": "Title 12"}
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    preview = workflow.execute("preview", config_path=config, evidence=evidence, generate=True)["candidates"][0]
    assert preview["candidate"]["supporting_samples"] == tuple(f"held-out:{i}" for i in range(14))
    assert preview["comparison"]["improves_safely"]
    assert workflow.execute("apply", config_path=config, evidence=evidence, generate=True)["tier"] == 2


@pytest.mark.parametrize("tamper", [
    None, "rule", "old", "comparison", "duplicate", "evidence", "config", "other_task", "legacy", "other_id",
])
def test_replay_selected_ai_preview_does_not_call_model_or_apply(tmp_path, monkeypatch, capsys, tamper):
    from omnicrawler import sdk
    from omnicrawler.cli import main

    path, _, evidence, bundle = _fixture(tmp_path, count=14)
    _fixture_provider(monkeypatch)
    main(["repair", "preview", "-c", str(path), "--evidence", str(evidence), "--generate"])
    preview = json.loads(capsys.readouterr().out)
    item = preview["candidates"][0]
    preview_path = tmp_path / "chosen-preview.json"
    cid = item["candidate"]["candidate_id"]

    def forbidden(*_args, **_kwargs):
        pytest.fail("Replay must not contact a provider, take an execution lease, or write state")

    for name in ("build_provider", "_publish", "session_lease", "atomic_write", "ObservationStore"):
        monkeypatch.setattr(workflow, name, forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    if tamper == "rule":
        item["candidate"]["new_rule"] = ".other"
    elif tamper == "old":
        item["candidate"]["old_rule"] = ".wrong"
    elif tamper == "comparison":
        item["comparison"]["new_quality"] = 0.5
    elif tamper == "duplicate":
        preview["candidates"].append(item)
    elif tamper == "evidence":
        bundle["current"][0]["expected"][0]["title"] = "Edited label"
        evidence.write_text(json.dumps(bundle), encoding="utf-8")
    elif tamper == "config":
        with path.open("a", encoding="utf-8") as stream:
            stream.write("crawl: {max_pages: 21}\n")
    elif tamper == "other_task":
        copy = tmp_path / "other.yaml"
        copy.write_bytes(path.read_bytes())
        path = copy
    elif tamper == "legacy":
        del preview["replay_binding"]
    elif tamper == "other_id":
        cid = "not-selected"
    preview_path.write_text(json.dumps(preview), encoding="utf-8")
    before = {str(f): f.read_bytes() for f in tmp_path.rglob("*") if f.is_file()}

    def sdk_replay():
        return sdk.replay_repair(path, evidence_path=str(evidence), preview_path=preview_path, candidate_id=cid)

    if tamper:
        with pytest.raises(ValueError) as rejected:
            workflow.execute("replay", config_path=path, evidence=evidence, preview_path=preview_path, candidate_id=cid)
        with pytest.raises(ValueError) as sdk_error:
            sdk_replay()
        assert str(sdk_error.value) == str(rejected.value)
    else:
        main(["repair", "replay", "-c", str(path), "--evidence", str(evidence), "--from-preview", str(preview_path),
              "--candidate-id", cid])
        replay = json.loads(capsys.readouterr().out)
        assert replay["status"] == "replayed" and not replay["applied"] and not replay["model_called"]
        assert replay["candidate_id"] == cid and replay["rule"]["new_rule"] == ".new"
        assert replay["comparison"] == item["comparison"]
        assert replay["comparison"]["new_records"] == 14 and replay["comparison"]["improves_safely"]
        # The SDK keeps Python tuples; compare the complete wire representation.
        encoded = json.dumps(sdk_replay())
        assert json.loads(encoded) == replay
        assert "Title 0" not in encoded and "example.test" not in encoded and "<div" not in encoded
    assert {str(f): f.read_bytes() for f in tmp_path.rglob("*") if f.is_file()} == before


def test_replay_selected_local_preview_does_not_call_model_or_apply(tmp_path, monkeypatch):
    path, candidate, evidence, _bundle = _fixture(tmp_path, count=14)
    path.write_text(path.read_text(encoding="utf-8").replace(
        "ai: {mode: local, privacy: {allow_page_text: true}}",
        "ai: {mode: local, privacy: {allow_page_text: true}, default_provider: x, "
        "providers: {x: {type: openai_compatible, base_url: 'https://example.test/v1', "
        "model: fixture, api_key: fixture-only}}}"), encoding="utf-8")
    preview = workflow.execute("preview", config_path=path, evidence=evidence, candidate_path=candidate)
    item = preview["candidates"][0]
    assert item["candidate"]["origin"] == "local" and "replay_binding" in preview

    def forbidden(*_args, **_kwargs):
        pytest.fail("Replay must not contact a provider, take an execution lease, or write state")

    for name in ("build_provider", "_publish", "session_lease", "atomic_write", "ObservationStore"):
        monkeypatch.setattr(workflow, name, forbidden)
    preview_path = tmp_path / "local-preview.json"
    preview_path.write_text(json.dumps(preview), encoding="utf-8")
    before = {str(f): f.read_bytes() for f in tmp_path.rglob("*") if f.is_file()}
    replay = workflow.execute("replay", config_path=path, evidence=evidence, preview_path=preview_path,
                              candidate_id=item["candidate"]["candidate_id"])
    assert replay["status"] == "replayed" and replay["rule"]["origin"] == "local"
    assert replay["comparison"] == item["comparison"] and replay["model_called"] is False
    assert replay["applied"] is False
    assert {str(f): f.read_bytes() for f in tmp_path.rglob("*") if f.is_file()} == before


def test_sdk_replay_without_workspace_reproduces_history_regression(tmp_path, monkeypatch):
    from omnicrawler import sdk

    path, _, evidence, bundle = _fixture(tmp_path, count=14)
    _fixture_provider(monkeypatch)
    historical = bundle["historical"][0]
    historical["html"] = historical["html"].replace('class="old new"', 'class="old"')
    evidence.write_text(json.dumps(bundle), encoding="utf-8")
    preview = workflow.execute("preview", config_path=path, evidence=evidence, generate=True)
    entry = preview["candidates"][0]
    # Only the explicit preview is needed, not cached observations or the original provider.
    workspace = tmp_path / "work"
    archived = workspace.rename(tmp_path / "archived")
    monkeypatch.setattr(workflow, "build_provider", lambda *a, **kw: pytest.fail("unexpected model access"))
    result = sdk.replay_repair(
        str(path), evidence_path=evidence, preview_path=str(archived / "repair-preview.json"),
        candidate_id=entry["candidate"]["candidate_id"],
    )
    assert result["status"] == "replayed" and not result["applied"] and not result["model_called"]
    assert result["comparison"] == entry["comparison"]
    assert not result["comparison"]["historical_compatible"]
    assert not result["comparison"]["improves_safely"]
    assert not workspace.exists()


def test_observe_database_failure_does_not_commit_first_seen_candidate(tmp_path, capsys):
    import sqlite3
    from contextlib import closing

    from omnicrawler.cli import main

    config, candidate, evidence, _ = _fixture(tmp_path)
    work = tmp_path / "work"
    args = ["-c", str(config), "--evidence", str(evidence)]
    main(["repair", "apply", *args, "--candidate", str(candidate)])
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "applied" and result["tier"] == 1
    active = work / ".repair-active.json"
    state = json.loads(active.read_bytes())
    assert state["format"] == 1 and state["phase"] == "applied"
    history = tmp_path / state["history"]
    preview = work / "repair-preview.json"
    readback_paths = (config, active, history, preview)
    prior = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in readback_paths}
    database = work / "observation.sqlite3"

    def sql_state(connection):
        return (connection.execute("SELECT * FROM obs_candidates ORDER BY candidate_id").fetchall(),
                connection.execute("SELECT * FROM obs_evidence ORDER BY candidate_id").fetchall())

    with closing(sqlite3.connect(database)) as connection:
        # Keep a real applied format-1 receipt, but reproduce a legacy/restored
        # DB without its candidate row. Never fabricate an application count.
        with connection:
            connection.execute("DELETE FROM obs_candidates WHERE candidate_id=?", (result["candidate_id"],))
            connection.execute(
                "INSERT INTO obs_candidates "
                "(candidate_id,field,rule_type,first_seen_ts,last_seen_ts,observation_rounds,verified_streak) "
                "VALUES ('other','title','css',1,2,7,2)"
            )
            connection.execute("INSERT INTO obs_evidence VALUES ('other','committed')")
            connection.execute(
                "CREATE TRIGGER fail_observation BEFORE UPDATE ON obs_candidates "
                "BEGIN SELECT RAISE(ABORT, 'synthetic observation write refused'); END"
            )
        committed = sql_state(connection)
    with pytest.raises(SystemExit) as stopped:
        main(["repair", "observe", *args])
    failure = capsys.readouterr()
    assert stopped.value.code == 1 and "synthetic observation write refused" in failure.err
    assert failure.out == ""
    with closing(sqlite3.connect(database)) as connection:
        assert sql_state(connection) == committed
        with connection:
            connection.execute("DROP TRIGGER fail_observation")
    main(["repair", "observe", *args])
    successful = json.loads(capsys.readouterr().out)
    assert successful["status"] == "observing"
    observed, = successful["observations"]
    assert observed["candidate_id"] == result["candidate_id"]
    assert observed["applied_count"] == observed["verified_streak"] == observed["rollback_required"] == 0
    with closing(sqlite3.connect(database)) as connection:
        after = sql_state(connection)
        assert all(set(previous).issubset(now) for previous, now in zip(committed, after, strict=True))
        assert len(after[0]) == len(after[1]) == 2
    main(["repair", "observe", *args])
    assert json.loads(capsys.readouterr().out) == successful
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in readback_paths} == prior


def test_observe_refuses_new_evidence_after_interrupted_auto_rollback(tmp_path, monkeypatch, capsys):
    import sqlite3
    from contextlib import closing

    from omnicrawler.cli import main

    config, _, evidence, bundle = _fixture(tmp_path, count=14)
    original = config.read_bytes()
    _fixture_provider(monkeypatch)
    args = ["-c", str(config), "--evidence", str(evidence)]
    main(["repair", "apply", *args, "--generate"])
    applied = json.loads(capsys.readouterr().out)
    assert applied["status"] == "applied" and applied["tier"] == 2
    work = tmp_path / "work"
    state = work / ".repair-active.json"
    preview = work / "repair-preview.json"
    history = tmp_path / json.loads(state.read_bytes())["history"]
    old_delivery = work / "prior-delivery.jsonl"
    old_delivery.write_text('{"value":"already delivered"}\n', encoding="utf-8")
    protected = (config, state, preview, history, old_delivery)

    def stamps():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in protected}

    def evidence_round(number):
        original_html = bundle["current"][0]["html"]
        bundle["current"][0]["html"] = original_html.replace('class="new"', 'class="missing"') + f"<!--{number}-->"
        evidence.write_text(json.dumps(bundle), encoding="utf-8")
        bundle["current"][0]["html"] = original_html

    evidence_round(1)
    main(["repair", "observe", *args])
    assert json.loads(capsys.readouterr().out)["status"] == "observing"
    active = stamps()
    writer = workflow.atomic_write

    def interrupted(path, data):
        if path == config:
            raise OSError("synthetic interrupted config replacement")
        writer(path, data)

    evidence_round(2)
    with monkeypatch.context() as patch:
        patch.setattr(workflow, "atomic_write", interrupted)
        with pytest.raises(SystemExit) as stopped:
            main(["repair", "observe", *args])
    failure = capsys.readouterr()
    assert stopped.value.code == 1 and "synthetic interrupted config replacement" in failure.err
    assert stamps() == active

    def durable_rows():
        with closing(sqlite3.connect(work / "observation.sqlite3")) as connection:
            flags = connection.execute(
                "SELECT rollback_required, regression_count FROM obs_candidates WHERE candidate_id=?",
                (applied["candidate_id"],),
            ).fetchone()
            tables = (connection.execute("SELECT * FROM obs_candidates ORDER BY candidate_id").fetchall(),
                      connection.execute("SELECT * FROM obs_evidence ORDER BY candidate_id,evidence_sha256").fetchall())
        return flags, tables

    flags, durable = durable_rows()
    assert flags == (1, 2)
    for number in (2, 3):
        evidence_round(number)  # exact replay and previously unseen evidence
        with pytest.raises(SystemExit) as pending:
            main(["repair", "observe", *args])
        refused = capsys.readouterr()
        assert pending.value.code == 1 and "已有待完成的回滚，未记录新的观察；请执行 repair rollback" in refused.err
        assert refused.out == ""
        assert durable_rows() == (flags, durable)
        assert stamps() == active

    main(["repair", "rollback", "-c", str(config)])
    assert json.loads(capsys.readouterr().out) == {"status": "rolled_back", "candidate_id": applied["candidate_id"]}
    assert config.read_bytes() == original
    assert durable_rows()[0] == (0, 0)
    assert durable_rows()[1][1] == durable[1]
    for artifact in (preview, history, old_delivery):
        assert (artifact.read_bytes(), artifact.stat().st_mtime_ns) == active[artifact]
    main(["repair", "rollback", "-c", str(config)])
    assert json.loads(capsys.readouterr().out) == {"status": "no_active_repair"}


def test_apply_selected_ai_preview_binds_project_evidence_and_ai_permission(tmp_path, monkeypatch):
    config, _, evidence, _ = _fixture(tmp_path, count=14)
    _fixture_provider(monkeypatch)
    before = config.read_bytes()
    preview = workflow.execute("preview", config_path=config, evidence=evidence, generate=True)
    preview_path = tmp_path / "selected-preview.json"
    preview_path.write_text(json.dumps(preview, ensure_ascii=False), encoding="utf-8")
    candidate_id = preview["candidates"][0]["candidate"]["candidate_id"]
    assert config.read_bytes() == before
    # Selected preview applies exactly that candidate, without regenerating.
    calls = {"n": 0}
    def counted(*args, **kwargs):
        calls["n"] += 1
        return provider
    provider = SimpleNamespace(check_content_allowed=lambda *_: None, generate=lambda _: SimpleNamespace(text='{"rule_type":"css","selector":".new"}'))
    monkeypatch.setattr(workflow, "build_provider", counted)
    # Cross-project and changed evidence must be rejected before any write.
    other = tmp_path / "other"
    other.mkdir()
    other_config = other / "task.yaml"
    other_config.write_text(config.read_text(encoding="utf-8").replace("workspace: work", "workspace: other-work"), encoding="utf-8")
    with pytest.raises(ValueError, match="不一致"):
        workflow.execute("apply", config_path=other_config, evidence=evidence, preview_path=preview_path, candidate_id=candidate_id)
    assert not (other / "other-work").exists()
    original_evidence = evidence.read_bytes()
    changed = json.loads(original_evidence)
    changed["current"][0]["html"] += "<!--changed material-->"
    evidence.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ValueError, match="不一致"):
        workflow.execute("apply", config_path=config, evidence=evidence, preview_path=preview_path, candidate_id=candidate_id)
    evidence.write_bytes(original_evidence)
    # Revoking AI after preview changes the bound config and must reject.
    with pytest.raises(ValueError, match="唯一"):
        workflow.execute("apply", config_path=config, evidence=evidence, preview_path=preview_path, candidate_id="not-selected")
    disabled = config.read_text(encoding="utf-8").replace("mode: local", "mode: disabled")
    config.write_text(disabled, encoding="utf-8")
    revoked_bytes = config.read_bytes()
    with pytest.raises(ValueError, match="不一致"):
        workflow.execute("apply", config_path=config, evidence=evidence, preview_path=preview_path, candidate_id=candidate_id)
    assert config.read_bytes() == revoked_bytes
    config.write_bytes(before)
    result = workflow.execute("apply", config_path=config, evidence=evidence, preview_path=preview_path, candidate_id=candidate_id)
    assert result["status"] == "applied" and result["candidate_id"] == candidate_id and calls["n"] == 0
    assert load_config(config).section("extract")["fields"]["title"]["selector"] == ".new"
    assert workflow.execute("rollback", config_path=config)["status"] == "rolled_back"
    assert config.read_bytes() == before
