"""Signed benchmark receipts: badge admission and fail-closed rejection rules."""
from __future__ import annotations

import copy
import hashlib
from datetime import UTC, datetime

import pytest

from omnicrawler.plugins import signing
from omnicrawler.services import benchmark_admission as admission

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _payload(**overrides):
    value = {
        "receipt_id": "r-1",
        "package": {"name": "route-a", "version": "1.0.0", "sha256": _digest("package")},
        "platform": "windows-11-x86_64",
        "provider": "builtin",
        "task_family": "tender-catalog",
        "suite": "T7",
        "execution": "ran",
        "sample_sha256": _digest("sample"),
        "raw_receipt_sha256": _digest("raw"),
        "denominator": 77,
        "passed": 58,
        "total": 77,
        "attempts": 77,
        "successes": 77,
        "failures": 0,
        "requests_budget": 60,
        "requests_used": 60,
        "warm_state": "cold",
        "issued_at": "2026-12-01T00:00:00Z",
        "valid_until": "2027-01-01T00:00:00Z",
    }
    value.update(overrides)
    return value


@pytest.fixture
def keys():
    private, public = signing.generate_keypair()
    return private, {"reviewer": public.decode("utf-8")}


def _signed(keys, payload=None):
    private, _roots = keys
    return admission.sign_receipt(payload or _payload(), private, key_id="reviewer")


def test_valid_signed_receipt_gets_badge_with_explicit_bindings(keys):
    receipt = _signed(keys)
    decision = admission.evaluate_receipt(
        receipt, trusted_keys=keys[1], now=NOW,
        expected_package_sha256=_digest("package"), expected_platform="windows-11-x86_64",
        expected_provider="builtin", expected_task_family="tender-catalog",
        expected_suite="T7", expected_sample_sha256=_digest("sample"),
    )
    assert decision["eligible"] is True and decision["badge"] is True
    assert decision["reasons"] == []
    assert decision["coverage"] == pytest.approx(58 / 77)
    assert decision["payload"]["receipt_id"] == "r-1"


def test_unsigned_benchmark_history_is_not_a_badge():
    payload = _payload()
    decision = admission.evaluate_receipt(payload, trusted_keys={}, now=NOW)
    assert decision["eligible"] is False and decision["badge"] is False
    assert "invalid_schema" in decision["reasons"] and "missing_signature" in decision["reasons"]


@pytest.mark.parametrize("mutate,reason", [
    (lambda p: p.update(passed=76), "invalid_signature"),
    (lambda p: p.update(receipt_id="tampered"), "invalid_signature"),
])
def test_tampered_payload_fails_signature(keys, mutate, reason):
    receipt = _signed(keys)
    mutate(receipt["payload"])
    decision = admission.evaluate_receipt(receipt, trusted_keys=keys[1], now=NOW)
    assert decision["eligible"] is False and decision["badge"] is False
    assert reason in decision["reasons"]


def test_unknown_issuer_and_missing_signature_are_rejected(keys):
    receipt = _signed(keys)
    assert "unknown_issuer" in admission.evaluate_receipt(receipt, trusted_keys={}, now=NOW)["reasons"]
    receipt["signature"] = ""
    assert "missing_signature" in admission.evaluate_receipt(receipt, trusted_keys=keys[1], now=NOW)["reasons"]


@pytest.mark.parametrize("overrides,reason", [
    ({"valid_until": "2026-12-01T00:00:01Z"}, "expired"),
    ({"issued_at": "2027-02-01T00:00:00Z", "valid_until": "2027-03-01T00:00:00Z"}, "not_yet_valid"),
    ({"execution": "installed_only"}, "not_executed"),
    ({"successes": 76, "failures": 1}, "failed_attempts"),
    ({"requests_used": 61}, "request_budget_exceeded"),
    ({"total": 76}, "denominator_mismatch"),
    ({"failures": 1}, "attempts_inconsistent"),
    ({"raw_receipt_sha256": ""}, "missing_raw_receipt_digest"),
    ({"provider": "unknown"}, "invalid_provider"),
])
def test_single_fault_blocks_badge(keys, overrides, reason):
    receipt = _signed(keys, _payload(**overrides))
    decision = admission.evaluate_receipt(receipt, trusted_keys=keys[1], now=NOW)
    assert decision["eligible"] is False and decision["badge"] is False
    assert reason in decision["reasons"]


@pytest.mark.parametrize("criterion,wanted,reason", [
    ("expected_package_sha256", _digest("wrong-package"), "package_digest_mismatch"),
    ("expected_platform", "linux-x86_64", "platform_mismatch"),
    ("expected_provider", "market", "provider_mismatch"),
    ("expected_task_family", "other-family", "task_family_mismatch"),
    ("expected_suite", "T5", "suite_mismatch"),
    ("expected_sample_sha256", _digest("wrong-sample"), "sample_mismatch"),
])
def test_expectation_binding_rejects_wrong_context(keys, criterion, wanted, reason):
    decision = admission.evaluate_receipt(
        _signed(keys), trusted_keys=keys[1], now=NOW, **{criterion: wanted},
    )
    assert decision["eligible"] is False and reason in decision["reasons"]


def test_cold_warm_mixing_and_other_groups_are_not_comparable(keys):
    cold = _signed(keys, _payload(warm_state="cold"))
    warm = _signed(keys, _payload(receipt_id="r-warm", warm_state="warm"))
    decision = admission.compare_receipts(cold, warm, trusted_keys=keys[1], now=NOW)
    assert decision["comparable"] is False
    assert "mixed_cold_warm" in decision["reasons"] and decision["coverage_delta"] is None
    same_cold = _signed(keys, _payload(receipt_id="r-2", passed=60))
    same = admission.compare_receipts(cold, same_cold, trusted_keys=keys[1], now=NOW)
    assert same["comparable"] is True and same["coverage_delta"] == pytest.approx(2 / 77)


def test_group_comparable_separates_warm_and_rejects_invalid(keys):
    cold = _signed(keys, _payload(receipt_id="c1", warm_state="cold"))
    warm = _signed(keys, _payload(receipt_id="w1", warm_state="warm"))
    bad = _signed(keys, _payload(receipt_id="bad", warm_state="cold"))
    bad["payload"]["passed"] = 77  # signature no longer covers this payload
    grouped = admission.group_comparable([cold, warm, bad], trusted_keys=keys[1], now=NOW)
    assert grouped["eligible_count"] == 2
    assert len(grouped["rankings"]) == 2
    assert {item["receipt_id"] for item in grouped["rejected"]} == {"bad"}
    assert all(set(item["group_key"]) == {
        "task_family", "suite", "platform", "sample_sha256", "requests_budget", "warm_state"
    } for item in grouped["rankings"])


def test_bool_is_not_an_integer_denominator(keys):
    receipt = _signed(keys, _payload(denominator=True, total=True))
    decision = admission.evaluate_receipt(receipt, trusted_keys=keys[1], now=NOW)
    assert decision["eligible"] is False
    assert "invalid_denominator" in decision["reasons"]


def test_payload_copy_does_not_mutate_caller(keys):
    original = _payload()
    receipt = _signed(keys, original)
    before = copy.deepcopy(receipt)
    admission.evaluate_receipt(receipt, trusted_keys=keys[1], now=NOW)
    assert receipt == before


def _builder_payload(**overrides):
    values = {
        "receipt_id": "built-1",
        "package_name": "route-a",
        "package_version": "1.0.0",
        "package_sha256": _digest("package"),
        "provider": "builtin",
        "task_family": "tender-catalog",
        "suite": "T7",
        "sample_sha256": _digest("sample"),
        "raw_receipt_sha256": _digest("raw"),
        "denominator": 77,
        "passed": 58,
        "attempts": 77,
        "failures": 0,
        "requests_budget": 60,
        "requests_used": 60,
        "warm_state": "cold",
        "issued_at": "2026-12-01T00:00:00Z",
        "valid_until": "2027-01-01T00:00:00Z",
    }
    values.update(overrides)
    return admission.build_receipt_payload(**values)


def test_builder_and_issue_receipt_produce_an_admissible_receipt(keys):
    private, roots = keys
    payload = _builder_payload()
    assert payload["successes"] == 77 and payload["total"] == 77
    receipt = admission.issue_receipt(payload, private, key_id="reviewer")
    decision = admission.evaluate_receipt(receipt, trusted_keys=roots, now=NOW)
    assert decision["eligible"] and decision["coverage"] == pytest.approx(58 / 77)


def test_builder_keeps_failed_attempts_in_denominator_but_badge_rejects(keys):
    private, roots = keys
    payload = _builder_payload(attempts=77, failures=1)
    assert payload["successes"] == 76 and payload["denominator"] == 77
    receipt = admission.issue_receipt(payload, private, key_id="reviewer")
    decision = admission.evaluate_receipt(receipt, trusted_keys=roots, now=NOW)
    assert decision["eligible"] is False and "failed_attempts" in decision["reasons"]


@pytest.mark.parametrize("overrides,message", [
    ({"denominator": 0, "passed": 0}, "invalid_denominator"),
    ({"attempts": 1, "failures": 2}, "must be positive"),
    ({"issued_at": "2030-01-01T00:00:00Z", "valid_until": "2020-01-01T00:00:00Z"}, "invalid_validity_window"),
    ({"package_sha256": "bad"}, "invalid_package_digest"),
])
def test_builder_rejects_structurally_invalid_payload(overrides, message):
    with pytest.raises(ValueError, match=message):
        _builder_payload(**overrides)


def test_three_provider_receipts_share_one_group_and_invalid_is_rejected(keys):
    private, roots = keys
    receipts = []
    for index, (provider, passed) in enumerate((("builtin", 58), ("market", 60), ("handwritten", 55))):
        payload = _builder_payload(receipt_id=f"provider-{index}", provider=provider, passed=passed)
        receipts.append(admission.issue_receipt(payload, private, key_id="reviewer"))
    bad = admission.issue_receipt(_builder_payload(receipt_id="bad", provider="market"), private,
                                  key_id="reviewer")
    bad["payload"]["passed"] = 77
    grouped = admission.group_comparable([*receipts, bad], trusted_keys=roots, now=NOW)
    assert grouped["eligible_count"] == 3 and len(grouped["rankings"]) == 1
    assert [entry["provider"] for entry in grouped["rankings"][0]["entries"]] == [
        "market", "builtin", "handwritten",
    ]
    assert len(grouped["rejected"]) == 1



def test_public_receipt_exposes_only_whitelisted_fields(keys):
    private, roots = keys
    payload = _builder_payload(receipt_id="public-1")
    payload["local_path"] = "C:/private/workspace"
    payload["note"] = "secret note"
    receipt = admission.issue_receipt(payload, private, key_id="reviewer")
    public = admission.public_receipt(receipt, trusted_keys=roots, now=NOW)
    assert public is not None
    assert public["receipt_id"] == "public-1" and public["issuer"] == "reviewer"
    assert "local_path" not in public and "note" not in public
    assert set(public) == {
        "receipt_id", "platform", "provider", "task_family", "suite", "execution", "warm_state",
        "sample_sha256", "raw_receipt_sha256", "denominator", "passed", "total", "attempts",
        "successes", "failures", "requests_budget", "requests_used", "issued_at", "valid_until",
        "issuer", "package", "coverage",
    }


def test_public_receipt_is_none_for_rejected_or_missing_denominator(keys):
    private, roots = keys
    missing = _payload()
    del missing["denominator"]
    bad = admission.sign_receipt(missing, private, key_id="reviewer")
    assert admission.public_receipt(bad, trusted_keys=roots, now=NOW) is None
    tampered = _signed(keys)
    tampered["payload"]["passed"] = 1
    assert admission.public_receipt(tampered, trusted_keys=roots, now=NOW) is None


def test_group_comparable_rejects_duplicate_receipt_ids_with_different_payloads(keys):
    private, roots = keys
    first = admission.issue_receipt(_builder_payload(receipt_id="dup-1", passed=58), private, key_id="reviewer")
    second = admission.issue_receipt(_builder_payload(receipt_id="dup-1", passed=60), private, key_id="reviewer")
    other = admission.issue_receipt(_builder_payload(receipt_id="unique-1", passed=40), private, key_id="reviewer")
    grouped = admission.group_comparable([first, second, other], trusted_keys=roots, now=NOW)
    assert grouped["eligible_count"] == 1
    assert grouped["duplicate_receipt_ids"] == ["dup-1"]
    assert any(item["receipt_id"] == "dup-1" and "duplicate_receipt_id" in item["reasons"]
               for item in grouped["rejected"])
    assert len(grouped["rankings"]) == 1
    assert [e["receipt_id"] for e in grouped["rankings"][0]["entries"]] == ["unique-1"]
