"""The recovery overview describes only the pending custody it actually observed."""
from __future__ import annotations

from omnicrawler.runtime import recovery
from omnicrawler.services.verified_delivery import PendingDeliveryCustody


def test_overview_projects_only_a_matching_unfinished_custody_observation(monkeypatch):
    class DatabaseHint:
        def is_file(self):
            return True

        def __str__(self):
            return "fixture-state"

    latest = None
    pending = None
    reads = []
    database = DatabaseHint()
    config = object()

    class FakeState:
        def __init__(self, path):
            assert path is database
            reads.append("state")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def stats(self):
            return {}

        def latest_run(self):
            reads.append("latest")
            return latest

        def latest_local_seed_admission(self):
            return None

        def discovery_coverage(self, run_id, *, limit):
            assert latest is not None and run_id == latest["run_id"] and limit == 20
            return {}

    def observe(conf):
        assert conf is config
        reads.append("custody")
        return pending

    def previews(*args):
        return {"continue": {"available": False, "effect": "fixture no resume"},
                "retry-failed": {"available": False}, "relogin": {"available": True}}

    center = recovery.RecoveryCenter.__new__(recovery.RecoveryCenter)
    center.config = config
    center.database = database
    monkeypatch.setattr(recovery, "StateStore", FakeState)
    monkeypatch.setattr(recovery, "pending_delivery_custody", observe)
    monkeypatch.setattr(recovery, "batch_needs_fresh_run", lambda *_: False)
    monkeypatch.setattr(center, "_action_previews", previews)
    owner = PendingDeliveryCustody("run-a", "run-before")

    cases = (
        ({"run_id": "run-a", "status": "running", "finished_at": None}, owner, True),
        ({"run_id": "run-a", "status": "retrying", "finished_at": None}, owner, True),
        ({"run_id": "run-b", "status": "running", "finished_at": None}, owner, False),
        ({"run_id": "run-a", "status": "succeeded", "finished_at": "done"}, owner, False),
        ({"run_id": "run-a", "status": "running", "finished_at": "done"}, owner, False),
        ({"run_id": "run-a", "status": "running"}, owner, False),
        ({"run_id": "run-a", "status": "running", "finished_at": None}, None, False),
        (None, owner, False),
    )
    for latest, pending, observed in cases:
        reads.clear()
        result = center.overview()
        assert reads == ["state", "latest", "custody"]
        assert result["status"] == "ready" and result["latest_run"] is latest
        if observed:
            assert result["publication_custody"] == "observed_terminal_unconfirmed"
        else:
            assert "publication_custody" not in result
        if pending is not None:
            assert result["recommended_action"] == "inspect_logs"
            assert result["action_previews"]["continue"] == {
                "available": False, "effect": owner.guidance(), "run_id": owner.run_id,
            }
        else:
            assert result["recommended_action"] == "relogin"
            assert result["action_previews"]["continue"]["effect"] == "fixture no resume"
