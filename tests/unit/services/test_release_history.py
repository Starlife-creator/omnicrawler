"""Public and locally observed views over published release history."""
from __future__ import annotations

import hashlib
import json

from omnicrawler.services.event_history import replay_release_history

OBSERVED = "2026-12-31T17:00:00+08:00"


def obs(value, published, release_id, *, period="2025-01", measure="monthly_change", unit="persons",
        action="release", quote=None, observed_at=OBSERVED, timezone="America/New_York"):
    return {
        "release_id": release_id,
        "period": period,
        "measure": measure,
        "unit": unit,
        "action": action,
        "value": None if action == "withdraw" else value,
        "quote": quote if quote is not None else f"Monthly employment change was {value}.",
        "source_url": f"https://example.invalid/releases/{release_id}",
        "document_sha256": hashlib.sha256(release_id.encode()).hexdigest(),
        "published_at": published,
        "published_timezone": timezone,
        "published_text": f"embargoed until {published}",
        "observed_at": observed_at,
    }


def bls_releases():
    return [
        obs(143000, "2025-02-07T08:30:00-05:00", "USDL-25-0133",
            quote="Total nonfarm payroll employment rose by 143,000 in January, "
                  "and the unemployment rate edged down to 4.0 percent."),
        obs(125000, "2025-03-07T08:30:00-05:00", "USDL-25-0296",
            quote="The change in total nonfarm payroll employment for January was revised down by 18,000, "
                  "from +143,000 to +125,000."),
        obs(111000, "2025-04-04T08:30:00-04:00", "USDL-25-0452",
            quote="The change in total nonfarm payroll employment for January was revised down by 14,000, "
                  "from +125,000 to +111,000."),
    ]


def read(observations, as_of, basis="public", **kwargs):
    return replay_release_history(observations, as_of=as_of, basis=basis, period="2025-01", **kwargs)


def test_late_discovery_does_not_renumber_local_history():
    events = bls_releases()
    events[1]["observed_at"] = "2025-03-07T15:00:00Z"
    cutoff = "2025-03-31T23:59:59-04:00"
    old = read([events[1]], cutoff, basis="local")
    later = read(events, cutoff, basis="local")
    assert old["edition"] == later["edition"] == 1
    assert old["history"] == later["history"]
    assert read(events, cutoff)["edition"] == 2


def test_three_bls_revisions_public_and_local_views_and_boundaries():
    events = bls_releases()
    first = read(events, "2025-02-28T23:59:59-05:00")
    assert first["status"] == "resolved" and first["value"] == 143000
    assert first["published_utc"] == "2025-02-07T13:30:00Z"
    assert first["published_timezone"] == "America/New_York" and first["edition"] == 1
    assert len(first["history"]) == 1 and "143,000" in first["quote"]
    assert "125,000" not in json.dumps(first) and "111,000" not in json.dumps(first)
    second = read(events, "2025-03-31T23:59:59-04:00")
    assert second["status"] == "resolved" and second["value"] == 125000
    assert second["published_utc"] == "2025-03-07T13:30:00Z" and second["edition"] == 2
    assert len(second["history"]) == 2
    assert second["history"][1]["supersedes"] == second["history"][0]["version_id"]
    assert "111,000" not in json.dumps(second)
    third = read(events, "2025-04-05T00:00:00-04:00")
    assert third["status"] == "resolved" and third["value"] == 111000
    assert third["published_utc"] == "2025-04-04T12:30:00Z" and third["edition"] == 3
    assert len(third["history"]) == 3
    local_gap = read(events, "2025-03-31T23:59:59-04:00", basis="local")
    assert local_gap["status"] == "unavailable" and local_gap["reason"] == "not_locally_observed_by_as_of"
    assert "143,000" not in json.dumps(local_gap) and "125,000" not in json.dumps(local_gap)
    local_now = read(events, "2026-12-31T17:00:00+08:00", basis="local")
    assert local_now["status"] == "resolved" and local_now["value"] == 111000
    assert read(events, "2025-02-07T13:29:59Z")["status"] == "unavailable"
    at_boundary = read(events, "2025-02-07T13:30:00Z")
    assert at_boundary["status"] == "resolved" and at_boundary["value"] == 143000


def test_out_of_order_input_does_not_change_public_history():
    ordered = bls_releases()
    shuffled = [ordered[2], ordered[0], ordered[1]]
    for at in ("2025-02-28T23:59:59-05:00", "2025-03-31T23:59:59-04:00", "2025-04-05T00:00:00-04:00"):
        left, right = read(ordered, at), read(shuffled, at)
        assert (left["status"], left["value"]) == (right["status"], right["value"])
        assert [x["version_id"] for x in left["history"]] == [x["version_id"] for x in right["history"]]


def test_reappearance_is_a_new_version_with_lineage():
    events = [
        obs(100, "2025-02-07T08:30:00-05:00", "R1"),
        obs(200, "2025-03-07T08:30:00-05:00", "R2"),
        obs(100, "2025-04-04T08:30:00-04:00", "R3"),
    ]
    values = [read(events, at)["value"] for at in (
        "2025-02-28T00:00:00Z", "2025-03-31T00:00:00Z", "2025-04-05T00:00:00Z")]
    assert values == [100, 200, 100]
    final = read(events, "2025-04-05T00:00:00Z")
    ids = [x["version_id"] for x in final["history"]]
    assert len(set(ids)) == 3 and final["history"][2]["value"] == final["history"][0]["value"]
    assert final["history"][2]["supersedes"] == final["history"][1]["version_id"]


def test_withdrawn_version_is_not_backdated_and_a_later_release_can_replace_it():
    events = [
        obs(143000, "2025-02-07T08:30:00-05:00", "R1"),
        obs(None, "2025-03-07T08:30:00-05:00", "W1", action="withdraw",
            quote="The January 2025 employment change estimate is withdrawn."),
        obs(999, "2025-04-04T08:30:00-04:00", "R2"),
    ]
    before = read(events, "2025-02-28T00:00:00Z")
    assert before["status"] == "resolved" and before["value"] == 143000
    pulled = read(events, "2025-03-31T00:00:00Z")
    assert pulled["status"] == "withdrawn" and pulled["value"] is None
    assert pulled["action"] == "withdraw" and pulled["history"][-1]["action"] == "withdraw"
    restored = read(events, "2025-04-05T00:00:00Z")
    assert restored["status"] == "resolved" and restored["value"] == 999
    assert len(restored["history"]) == 3


def test_date_only_release_is_not_public_early_and_same_day_versions_conflict():
    same_day = [obs(100, "2025-03-07", "D1"), obs(200, "2025-03-07", "D2")]
    early = read(same_day, "2025-03-07T10:00:00-05:00")
    assert early["status"] == "unavailable"
    assert "Monthly employment change" not in json.dumps(early)
    late = read(same_day, "2025-03-08T00:00:00-05:00")
    assert late["status"] == "conflict" and len(late["candidates"]) == 2
    assert {item["value"] for item in late["candidates"]} == {100, 200}
    mixed = [obs(100, "2025-03-07", "D1"),
             obs(200, "2025-03-07T08:30:00-05:00", "X1")]
    morning = read(mixed, "2025-03-07T10:00:00-05:00")
    assert morning["status"] == "resolved" and morning["value"] == 200
    end = read(mixed, "2025-03-08T00:00:00-05:00")
    assert end["status"] == "conflict" and len(end["candidates"]) == 2


def test_same_instant_in_different_timezones_conflicts_without_priority():
    events = [
        obs(100, "2025-03-07T08:30:00-05:00", "T1"),
        obs(101, "2025-03-07T13:30:00Z", "T2"),
    ]
    before = read(events, "2025-03-07T13:29:59Z")
    assert before["status"] == "unavailable"
    conflict = read(events, "2025-03-07T14:00:00Z")
    assert conflict["status"] == "conflict" and len(conflict["candidates"]) == 2
    assert "value" not in conflict or conflict["value"] is None


def test_units_and_measures_are_not_interchanged():
    events = [obs(143000, "2025-02-07T08:30:00-05:00", "P1"),
              obs(143, "2025-02-07T08:30:00-05:00", "P2", unit="thousand persons")]
    unitless = read(events, "2025-03-01T00:00:00Z")
    assert unitless["status"] == "unit_required"
    assert unitless["available_units"] == ["persons", "thousand persons"]
    exact = read(events, "2025-03-01T00:00:00Z", unit="persons")
    assert exact["status"] == "resolved" and exact["value"] == 143000
    levels = [obs(160000, "2025-02-07T08:30:00-05:00", "L1", measure="level")]
    not_monthly = read(levels, "2025-03-01T00:00:00Z")
    assert not_monthly["status"] == "unavailable" and not_monthly["reason"] == "measure_not_evidenced"
    assert not_monthly["available_measures"] == ["level"]
    assert "160000" not in json.dumps(not_monthly)


def test_missing_middle_revision_is_flagged_against_declared_publications():
    events = bls_releases()
    missing_middle = [events[0], events[2]]
    schedule = ["2025-02-07T13:30:00Z", "2025-03-07T13:30:00Z", "2025-04-04T12:30:00Z"]
    march = read(missing_middle, "2025-03-31T23:59:59-04:00", expected_publications=schedule)
    assert march["status"] == "resolved" and march["value"] == 143000
    assert march["evidence_gap"] == {"expected_publications_by_as_of": 2,
                                     "observed_publications": 1}
    assert "125,000" not in json.dumps(march) and "111,000" not in json.dumps(march)
    april = read(missing_middle, "2025-04-05T00:00:00-04:00", expected_publications=schedule)
    assert april["value"] == 111000
    assert april["evidence_gap"] == {"expected_publications_by_as_of": 3, "observed_publications": 2}


def test_invalid_inputs_fail_closed_without_echoing_values():
    secret = "SECRET-VALUE-NEVER-LEAK"
    bad = [{"release_id": "x", "period": "2025-01", "measure": "monthly_change",
            "unit": "persons", "value": secret, "source_url": "u",
            "published_at": "2025-02-07T08:30:00-05:00"}]
    for result in (
            replay_release_history(bad, as_of="2025-03-01T00:00:00Z", period="2025-01"),
            replay_release_history([], as_of="yesterday", period="2025-01"),
            replay_release_history([], as_of="2025-03-01T00:00:00Z", basis="future", period="2025-01"),
    ):
        assert result["status"] == "needs_review"
        assert secret not in json.dumps(result)


def test_same_day_exact_times_choose_the_later_publication():
    events = [obs(100, "2025-03-07T08:30:00-05:00", "S1"),
              obs(200, "2025-03-07T14:00:00-05:00", "S2")]
    early = read(events, "2025-03-07T09:00:00-05:00")
    assert early["status"] == "resolved" and early["value"] == 100
    late = read(events, "2025-03-07T15:00:00-05:00")
    assert late["status"] == "resolved" and late["value"] == 200
    assert len(late["history"]) == 2
    assert late["history"][1]["supersedes"] == late["history"][0]["version_id"]


def test_undated_evidence_never_enters_a_public_history():
    secret = "UNDATED-SECRET-VALUE"
    item = obs(secret, "2025-02-07T08:30:00-05:00", "U1")
    item.pop("published_at")
    result = read([item], "2030-01-01T00:00:00Z")
    assert result["status"] == "needs_review" and result["reason"] == "invalid_published_at"
    assert "history" in result and result["history"] == []
    assert secret not in json.dumps(result)
