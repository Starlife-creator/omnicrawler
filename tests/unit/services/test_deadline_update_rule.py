from __future__ import annotations

from typing import Any

from omnicrawler.services.tender_review import review_deadline_update_case


def _valid() -> dict[str, Any]:
    return {
        "fetched": True, "row_count": 3, "buyer_match": True, "place_match": True,
        "reference_match": True, "predecessor_verified": True, "cancelled": False,
        "selected_lot": "LOT-0002", "changed_lots": ["LOT-0002"],
        "deadline_before": "2025-07-24T14:00:00+02:00", "deadline_after": "2025-08-08T14:00:00+02:00",
    }


def test_valid_same_chain_selected_lot_is_applied_and_only_deadline_changes() -> None:
    assert review_deadline_update_case(_valid()) == {"verdict": "apply", "changed_fields": ["deadline"], "reasons": []}


def test_unfetched_is_not_treated_as_an_empty_or_passing_negative() -> None:
    case = _valid()
    case["fetched"] = False
    case["row_count"] = None
    assert review_deadline_update_case(case)["verdict"] == "unfetched"
    assert review_deadline_update_case({**_valid(), "row_count": 0})["verdict"] == "review"


def test_all_required_negative_guards_do_not_apply() -> None:
    changes: list[dict[str, Any]] = [{"place_match": False}, {"buyer_match": False}, {"reference_match": False},
               {"predecessor_verified": False}, {"cancelled": True}, {"changed_lots": ["LOT-0001"]},
               {"changed_lots": ["LOT-0002", "LOT-0003"]}, {"deadline_before": "2025-07-24T14:00:00+02:00",
                                                                  "deadline_after": "2025-07-24T14:00:00+02:00"}]
    for change in changes:
        result = review_deadline_update_case({**_valid(), **change})
        assert result["verdict"] in {"reject", "review", "unfetched"}
        assert result["changed_fields"] == []


def test_missing_mismatched_or_offsetless_dates_are_review() -> None:
    for update in ({"deadline_after": None}, {"deadline_after": "2025-08-08T14:00:00"},
                   {"deadline_after": "not a date"}, {"deadline_after": "2025-07-24T12:00:00Z"}):
        case = {**_valid(), **update}
        result = review_deadline_update_case(case)
        if update["deadline_after"] == "2025-07-24T12:00:00Z":
            # Same instant as 14:00+02:00 is not a business change.
            assert result["verdict"] == "review" and "no_change" in result["reasons"]
        else:
            assert result["verdict"] == "review"
        assert result["changed_fields"] == []
