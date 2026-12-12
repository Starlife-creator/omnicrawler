"""Removal confirmation preserves incompleteness, isolation and transaction boundaries."""
import json
from dataclasses import replace

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.services.record_deletions import finalize_removed
from omnicrawler.state import StateStore

URL = "https://example.test/items"


def setup(tmp_path):
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump({"project": {"name": "Task", "task_id": "stable"},
                                  "source": {"seeds": [URL]},
                                  "updates": {"identity_fields": ["id"], "notifications": {
                                      "enabled": True, "include_removed": True, "webhook_url": "https://example.test/hook"}}}), encoding="utf8")
    return load_config(path)


def cycle(state, *, empty=False, status="succeeded", scope="scope", summary=None, task="stable", code=200):
    run = state.start_run("Task", "task.yaml", task_id=task)
    state.save_checkpoint(run, "setup", "setup", {"comparison_scope": scope, "semantic_settings": {"identity_fields": ["id"]}})
    response = FetchResult(CrawlRequest(URL), URL, code, {}, b"[]" if empty else b"data", 0)
    records = [] if empty else [ExtractedRecord(URL, "item", {"id": 1, "price": 100})]
    state.save_response(run, response, None)
    state.save_record_observation(run, response, records)
    state.track_semantic_changes(run, records, identity_fields=("id",))
    if status != "running":
        state.finish_run(run, status, summary or {})
    return run


@pytest.mark.parametrize("condition,reason", [
    ("running", "run_incomplete"), ("scope", "scope_changed_or_unknown"),
    ("budget", "collection_incomplete"), ("conditional", "conditional_response_coverage_unverified"),
])
def test_incomplete_or_changed_scope_cannot_emit_removal(tmp_path, condition, reason):
    config = setup(tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        cycle(state)
        after = cycle(state, empty=True, status="running" if condition == "running" else "succeeded",
                      scope="other" if condition == "scope" else "scope", code=304 if condition == "conditional" else 200,
                      summary={"export": {"delivery": {"budget_exhausted": True}}} if condition == "budget" else {})
        result = finalize_removed(config, state, after)
        assert result["removed"] == 0 and reason in result["reasons"]
        assert state.rows("SELECT * FROM target_deliveries") == []
        assert state.rows("SELECT * FROM stage_checkpoints WHERE stage='record_deletion'") == []


@pytest.mark.parametrize("queue_state", ["in_progress", "blocked"])
def test_provisional_removal_does_not_enqueue_events_for_uncovered_requests(tmp_path, queue_state):
    config = setup(tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        cycle(state)
        after = cycle(state, empty=True, status="running")
        outstanding = CrawlRequest("https://example.invalid/other")
        assert state.enqueue(outstanding)
        assert [r.fingerprint for r in state.claim(1)] == [outstanding.fingerprint]
        if queue_state == "blocked":
            state.mark_done(outstanding.fingerprint, status="blocked")

        result = finalize_removed(config, state, after, provisional_collection_status="succeeded")
        assert result["removed"] == 0 and result["reasons"] == ["collection_incomplete"]
        assert "collection_complete" not in result
        assert state.rows("SELECT 1 FROM target_deliveries") == []
        assert state.rows("SELECT 1 FROM semantic_changes WHERE change_type='removed'") == []
        assert state.rows("SELECT 1 FROM stage_checkpoints WHERE stage='record_deletion'") == []


def test_confirmed_removal_is_idempotent_and_transactional(tmp_path, monkeypatch):
    config = setup(tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        cycle(state)
        after = cycle(state, empty=True)
        import omnicrawler.services.record_deletions as service
        original = service.enqueue_event
        def failing(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("injected interruption")
        monkeypatch.setattr(service, "enqueue_event", failing)
        with pytest.raises(RuntimeError, match="interruption"):
            finalize_removed(config, state, after)
        assert state.rows("SELECT * FROM target_deliveries") == []
        assert state.rows("SELECT * FROM stage_checkpoints WHERE stage IN ('record_deletion','record_removal')") == []
        monkeypatch.setattr(service, "enqueue_event", original)
        result = finalize_removed(config, state, after)
        assert result["removed"] == 1
        assert finalize_removed(config, state, after) == result
        assert len(state.rows("SELECT * FROM target_deliveries")) == 1
        assert len(state.rows("SELECT * FROM semantic_changes WHERE change_type='removed'")) == 1
        returned = cycle(state)
        changes = state.rows("SELECT before_json,change_type FROM semantic_changes WHERE run_id=?", (returned,))
        assert changes == [{"before_json": None, "change_type": "added"}]
        assert json.loads(state.rows("SELECT data_json FROM entity_observations WHERE run_id=?", (returned,))[0]["data_json"])["price"] == 100


def test_other_task_tombstone_and_disabled_notice_do_not_affect_presence(tmp_path):
    config = setup(tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = cycle(state)
        assert finalize_removed(config, state, first)["reasons"] == ["baseline"]
        after = cycle(state, empty=True)
        assert finalize_removed(config, state, after)["removed"] == 1
        other = cycle(state, task="other")
        assert state.rows("SELECT change_type FROM semantic_changes WHERE run_id=?", (other,)) == [{"change_type": "added"}]
        disabled = replace(config, raw={**config.raw, "updates": {"notifications": {"enabled": False}}})
        assert finalize_removed(disabled, state, other)["reasons"] == ["disabled"]


def test_changed_domain_scope_or_unversioned_scope_cannot_confirm_absence(tmp_path):
    from omnicrawler.pipeline._run import _comparison_scope
    from omnicrawler.review.run_compare import compare_runs

    cfg = setup(tmp_path)

    def scope(domains):
        crawl = {**cfg.section("crawl"), "allow_domains": domains}
        return _comparison_scope(replace(cfg, raw={**cfg.raw, "crawl": crawl}))

    wider = scope(["a.example", "b.example"])
    assert wider == scope(["B.EXAMPLE", "a.example", "a.example"])
    narrow = scope(["a.example"])
    with StateStore(tmp_path / "state.sqlite3") as state:
        before = cycle(state, scope=wider)
        # Seed a positive record under the older, broader policy; it is not a deletion
        # merely because a later collection cannot see that domain.
        after = cycle(state, empty=True, scope=narrow)
        report = compare_runs(state, before, after)
        assert (report["removed"], report["possibly_removed"]) == (0, 1)
        assert "scope_changed_or_unknown" in finalize_removed(cfg, state, after)["reasons"]
        assert not state.rows("SELECT 1 FROM target_deliveries")

        # The old snapshot format did not fingerprint allow_domains at all, even if a policy
        # was set. Its original scope cannot be reconstructed on the first upgraded pass.
        import hashlib

        legacy = {key: cfg.section(key) for key in (
            "source", "extract", "selection", "browser", "http", "session", "updates", "quality",
        )}
        legacy["updates"] = {key: value for key, value in legacy["updates"].items() if key != "notifications"}
        legacy["crawl_scope"] = {key: cfg.section("crawl").get(key) for key in (
            "allow_patterns", "deny_patterns", "same_host", "max_depth",
        )}
        old_hash = hashlib.sha256(json.dumps(legacy, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        old = cycle(state, scope=old_hash)
        new = cycle(state, empty=True, scope=scope([]))
        assert compare_runs(state, old, new)["possibly_removed"] == 1
        assert "scope_changed_or_unknown" in finalize_removed(cfg, state, new)["reasons"]
        assert not state.rows("SELECT 1 FROM target_deliveries")


@pytest.mark.parametrize(("kind", "previous_scope"), [
    ("crawl", "6841d5514e72a0fa5eb21a661b638c3350de2b7669e5c1245f23a3fd97124cba"),
    ("browser", "0775247b0e1ff35d900d21200dcd6c3e6a63a630da85eea65c2c8e0a23ef11c7"),
])
def test_api_capture_scope_cannot_convert_filtered_evidence_to_deletion(tmp_path, kind, previous_scope):
    from omnicrawler.pipeline._run import _comparison_scope
    from omnicrawler.review.run_compare import compare_runs

    cfg = setup(tmp_path)

    def scope(origins=None):
        # Frozen before this change: only these two keys, no other defaults.
        raw = {"source": {"kind": kind}, "http": {"auto_browser_fallback": True}}
        if origins is not None:
            raw["browser"] = {"api_capture_origins": origins}
        before = json.dumps(raw)
        digest = _comparison_scope(replace(cfg, raw=raw))
        assert json.dumps(raw) == before
        return digest

    current = scope()
    assert current == scope([]) != previous_scope
    partner = scope(["https://api.example", "https://data.example:8443"])
    assert partner == scope(["https://data.example:8443/", "https://API.example:443", "https://api.example"])
    assert partner != scope(["https://api.example", "https://data.example:8444"])
    assert current != partner
    with StateStore(tmp_path / "scope.sqlite3") as state:
        before = cycle(state, scope=previous_scope)
        after = cycle(state, empty=True, scope=current)
        report = compare_runs(state, before, after)
        assert (report["removed"], report["possibly_removed"]) == (0, 1)
        assert "scope_changed_or_unknown" in finalize_removed(cfg, state, after)["reasons"]
        assert not state.rows("SELECT 1 FROM target_deliveries")
