"""Fail-closed admission for signed benchmark receipts (KRANK K73/G84).

This module separates measurement receipts from the existing unsigned throughput
history. A badge requires a valid signature from an explicitly trusted issuer,
complete sample/attempt denominators, a successful bounded run and a current
validity window. Invalid or incomparable receipts never become a ranking.
"""
from __future__ import annotations

import base64
import binascii
import json
import platform
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from ..plugins import signing

SCHEMA = "omnicrawler.benchmark_receipt.v1"
PROVIDERS = frozenset({"builtin", "market", "handwritten"})
WARM_STATES = frozenset({"cold", "warm"})
_HEX_LENGTH = 64


def current_platform_tag() -> str:
    """Stable host-platform tag used to bind a displayed receipt to this OS/CPU."""
    return f"{platform.system().lower()}-{platform.machine().lower()}"


def _canonical(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _is_hex_digest(value: object) -> bool:
    return (isinstance(value, str) and len(value) == _HEX_LENGTH
            and all(char in "0123456789abcdef" for char in value))


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 256


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _now(now: datetime | None) -> datetime:
    value = now if now is not None else datetime.now(UTC)
    if value.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return value.astimezone(UTC)


def sign_receipt(payload: Mapping[str, Any], private_pem: bytes, *, key_id: str) -> dict[str, Any]:
    """Create a signed envelope around a normalized benchmark payload."""
    if not isinstance(key_id, str) or not _is_text(key_id):
        raise ValueError("key_id must be a non-empty string")
    envelope_payload = dict(payload)
    signature = signing.sign_bytes(_canonical(envelope_payload), private_pem)
    return {
        "schema": SCHEMA,
        "key_id": key_id,
        "payload": envelope_payload,
        "signature": base64.b64encode(signature).decode("ascii"),
    }


def build_receipt_payload(
    *,
    receipt_id: str,
    package_name: str,
    package_version: str,
    package_sha256: str,
    provider: str,
    task_family: str,
    suite: str,
    sample_sha256: str,
    raw_receipt_sha256: str,
    denominator: int,
    passed: int,
    attempts: int,
    failures: int,
    requests_budget: int,
    requests_used: int,
    warm_state: str,
    issued_at: str,
    valid_until: str,
    platform_tag_value: str | None = None,
) -> dict[str, Any]:
    """Assemble a structurally valid v1 receipt payload; policy admission stays separate.

    Failed attempts and over-budget runs are allowed to be recorded (and remain in
    the denominator), but evaluate_receipt will reject them for a badge.
    """
    if failures < 0 or attempts < failures or attempts <= 0:
        raise ValueError("attempts must be positive and cover failures")
    payload = {
        "receipt_id": receipt_id,
        "package": {"name": package_name, "version": package_version, "sha256": package_sha256},
        "platform": platform_tag_value if platform_tag_value is not None else current_platform_tag(),
        "provider": provider,
        "task_family": task_family,
        "suite": suite,
        "execution": "ran",
        "sample_sha256": sample_sha256,
        "raw_receipt_sha256": raw_receipt_sha256,
        "denominator": denominator,
        "passed": passed,
        "total": denominator,
        "attempts": attempts,
        "successes": attempts - failures,
        "failures": failures,
        "requests_budget": requests_budget,
        "requests_used": requests_used,
        "warm_state": warm_state,
        "issued_at": issued_at,
        "valid_until": valid_until,
    }
    structural = set(_payload_issues(payload)) - {"failed_attempts", "request_budget_exceeded"}
    if structural:
        raise ValueError("invalid benchmark receipt payload: " + ", ".join(sorted(structural)))
    return payload


def issue_receipt(payload: Mapping[str, Any], private_pem: bytes, *, key_id: str) -> dict[str, Any]:
    """Sign a normalized payload only after checking its structure."""
    issues = set(_payload_issues(payload)) - {"failed_attempts", "request_budget_exceeded"}
    if issues:
        raise ValueError("invalid benchmark receipt payload: " + ", ".join(sorted(issues)))
    return sign_receipt(payload, private_pem, key_id=key_id)


def _payload_issues(payload: object) -> list[str]:
    if not isinstance(payload, Mapping):
        return ["invalid_payload"]
    reasons: set[str] = set()
    if not _is_text(payload.get("receipt_id")):
        reasons.add("missing_receipt_id")
    package = payload.get("package")
    if not isinstance(package, Mapping):
        reasons.add("missing_package")
    else:
        if not _is_text(package.get("name")) or not _is_text(package.get("version")):
            reasons.add("invalid_package")
        if not _is_hex_digest(package.get("sha256")):
            reasons.add("invalid_package_digest")
    if not _is_text(payload.get("platform")):
        reasons.add("missing_platform")
    if payload.get("provider") not in PROVIDERS:
        reasons.add("invalid_provider")
    if not _is_text(payload.get("task_family")):
        reasons.add("missing_task_family")
    if not _is_text(payload.get("suite")):
        reasons.add("missing_suite")
    if payload.get("execution") != "ran":
        reasons.add("not_executed")
    if payload.get("warm_state") not in WARM_STATES:
        reasons.add("invalid_warm_state")
    if not _is_hex_digest(payload.get("sample_sha256")):
        reasons.add("invalid_sample_digest")
    if not _is_hex_digest(payload.get("raw_receipt_sha256")):
        reasons.add("missing_raw_receipt_digest")
    denominator = payload.get("denominator")
    total = payload.get("total")
    passed = payload.get("passed")
    attempts = payload.get("attempts")
    failures = payload.get("failures")
    successes = payload.get("successes")
    if type(denominator) is not int or denominator <= 0:
        reasons.add("invalid_denominator")
    if type(total) is not int or total != denominator:
        reasons.add("denominator_mismatch")
    if type(passed) is not int or passed < 0 or type(total) is not int or passed > total:
        reasons.add("invalid_score")
    if type(attempts) is not int or attempts <= 0:
        reasons.add("invalid_attempts")
    if (type(failures) is not int or failures < 0 or type(successes) is not int or successes < 0
            or (type(attempts) is int and attempts != successes + failures)):
        reasons.add("attempts_inconsistent")
    if type(successes) is int and type(attempts) is int and successes != attempts:
        reasons.add("failed_attempts")
    if type(failures) is int and failures > 0:
        reasons.add("failed_attempts")
    budget = payload.get("requests_budget")
    used = payload.get("requests_used")
    if type(budget) is not int or budget <= 0:
        reasons.add("missing_request_budget")
    if type(used) is not int or used < 0:
        reasons.add("invalid_requests_used")
    elif type(budget) is int and used > budget:
        reasons.add("request_budget_exceeded")
    issued = _parse_time(payload.get("issued_at"))
    until = _parse_time(payload.get("valid_until"))
    if issued is None or until is None:
        reasons.add("invalid_validity_window")
    elif until <= issued:
        reasons.add("invalid_validity_window")
    return sorted(reasons)


def verify_receipt(receipt: object, trusted_keys: Mapping[str, str]) -> dict[str, Any]:
    """Verify envelope shape, trusted issuer and detached Ed25519 signature."""
    if not isinstance(receipt, Mapping):
        return {"valid": False, "reasons": ["invalid_envelope"], "payload": None, "key_id": None}
    reasons: list[str] = []
    if receipt.get("schema") != SCHEMA:
        reasons.append("invalid_schema")
    key_id = receipt.get("key_id")
    signature_text = receipt.get("signature")
    payload = receipt.get("payload")
    if not isinstance(key_id, str) or not _is_text(key_id):
        reasons.append("missing_key_id")
        public_key = None
    else:
        public_key = trusted_keys.get(key_id)
        if public_key is None:
            reasons.append("unknown_issuer")
    if not isinstance(signature_text, str) or not signature_text:
        reasons.append("missing_signature")
        signature = None
    else:
        try:
            signature = base64.b64decode(signature_text, validate=True)
        except (binascii.Error, ValueError):
            reasons.append("invalid_signature_encoding")
            signature = None
    if signature is not None and public_key is not None and isinstance(payload, Mapping):
        try:
            data = _canonical(payload)
        except (TypeError, ValueError):
            reasons.append("unserializable_payload")
        else:
            try:
                verified = signing.verify_bytes(data, signature, public_key)
            except (ImportError, ValueError, TypeError):
                verified = False
            if not verified:
                reasons.append("invalid_signature")
    reasons.extend(_payload_issues(payload))
    unique = sorted(set(reasons))
    return {"valid": not unique, "reasons": unique,
            "payload": dict(payload) if isinstance(payload, Mapping) else None, "key_id": key_id}


def evaluate_receipt(
    receipt: object,
    *,
    trusted_keys: Mapping[str, str],
    now: datetime | None = None,
    expected_package_sha256: str | None = None,
    expected_platform: str | None = None,
    expected_provider: str | None = None,
    expected_task_family: str | None = None,
    expected_suite: str | None = None,
    expected_sample_sha256: str | None = None,
) -> dict[str, Any]:
    """Return a fail-closed badge decision with explicit rejection reasons."""
    verified = verify_receipt(receipt, trusted_keys)
    reasons = set(verified["reasons"])
    raw_payload = verified["payload"]
    payload: Mapping[str, Any] = raw_payload if isinstance(raw_payload, Mapping) else {}
    raw_package = payload.get("package")
    package: Mapping[str, Any] = raw_package if isinstance(raw_package, Mapping) else {}
    expected = {
        "package_digest_mismatch": (expected_package_sha256, package.get("sha256") if isinstance(package.get("sha256"), str) else None),
        "platform_mismatch": (expected_platform, payload.get("platform") if isinstance(payload.get("platform"), str) else None),
        "provider_mismatch": (expected_provider, payload.get("provider") if isinstance(payload.get("provider"), str) else None),
        "task_family_mismatch": (expected_task_family, payload.get("task_family") if isinstance(payload.get("task_family"), str) else None),
        "suite_mismatch": (expected_suite, payload.get("suite") if isinstance(payload.get("suite"), str) else None),
        "sample_mismatch": (expected_sample_sha256, payload.get("sample_sha256") if isinstance(payload.get("sample_sha256"), str) else None),
    }
    for reason, (wanted, actual) in expected.items():
        if wanted is not None and actual != wanted:
            reasons.add(reason)
    issued = _parse_time(payload.get("issued_at"))
    until = _parse_time(payload.get("valid_until"))
    clock = _now(now)
    if issued is not None and until is not None and until > issued:
        if clock < issued:
            reasons.add("not_yet_valid")
        if clock >= until:
            reasons.add("expired")
    accepted = not reasons
    denominator = payload.get("denominator")
    passed = payload.get("passed")
    coverage = (float(passed) / float(denominator)
                if accepted and type(denominator) is int and denominator > 0 and type(passed) is int else None)
    return {
        "eligible": accepted,
        "badge": accepted,
        "reasons": sorted(reasons),
        "coverage": coverage,
        "receipt_id": payload.get("receipt_id") if isinstance(payload.get("receipt_id"), str) else None,
        "issuer": verified.get("key_id"),
        "payload": payload if accepted else None,
    }


def compare_receipts(
    first: object,
    second: object,
    *,
    trusted_keys: Mapping[str, str],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Reject cold/warm mixing and other incomparable signed-receipt pairs."""
    a = evaluate_receipt(first, trusted_keys=trusted_keys, now=now)
    b = evaluate_receipt(second, trusted_keys=trusted_keys, now=now)
    reasons: list[str] = []
    if not a["eligible"]:
        reasons.append("first_receipt_ineligible")
    if not b["eligible"]:
        reasons.append("second_receipt_ineligible")
    pa = a["payload"] if isinstance(a["payload"], Mapping) else {}
    pb = b["payload"] if isinstance(b["payload"], Mapping) else {}
    for field, label in (("task_family", "task_family_differs"), ("suite", "suite_differs"),
                         ("platform", "platform_differs"), ("sample_sha256", "sample_differs"),
                         ("requests_budget", "request_budget_differs"), ("warm_state", "mixed_cold_warm")):
        if pa.get(field) != pb.get(field):
            reasons.append(label)
    comparable = not reasons
    return {"comparable": comparable, "reasons": sorted(set(reasons)),
            "coverage_delta": (b["coverage"] - a["coverage"]) if comparable and a["coverage"] is not None and b["coverage"] is not None else None}


def group_comparable(receipts: Sequence[object], *, trusted_keys: Mapping[str, str],
                     now: datetime | None = None) -> dict[str, Any]:
    """Return eligible receipts grouped by task/sample/budget/platform/warm state."""
    accepted = []
    rejected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    duplicate_ids: set[str] = set()
    for item in receipts:
        decision = evaluate_receipt(item, trusted_keys=trusted_keys, now=now)
        if decision["eligible"] and isinstance(decision["payload"], Mapping):
            receipt_id = decision.get("receipt_id")
            if isinstance(receipt_id, str) and receipt_id in seen_ids:
                duplicate_ids.add(receipt_id)
                continue
            if isinstance(receipt_id, str):
                seen_ids.add(receipt_id)
            accepted.append(decision["payload"])
        else:
            rejected.append({"receipt_id": decision.get("receipt_id"), "reasons": decision["reasons"]})
    if duplicate_ids:
        accepted = [payload for payload in accepted if str(payload.get("receipt_id")) not in duplicate_ids]
        rejected.extend({"receipt_id": receipt_id, "reasons": ["duplicate_receipt_id"]}
                        for receipt_id in sorted(duplicate_ids))
    keys = ("task_family", "suite", "platform", "sample_sha256", "requests_budget", "warm_state")
    buckets: dict[bytes, list[Mapping[str, Any]]] = {}
    for payload in accepted:
        key = _canonical({name: payload.get(name) for name in keys})
        buckets.setdefault(key, []).append(payload)
    rankings = []
    for bucket in buckets.values():
        ordered = sorted(bucket, key=lambda p: (-(float(p.get("passed", 0)) / float(p.get("denominator", 1))), str(p.get("receipt_id"))))
        rankings.append({"group_key": {name: bucket[0].get(name) for name in keys},
                         "entries": [{"receipt_id": p.get("receipt_id"), "coverage": float(p.get("passed", 0)) / float(p.get("denominator", 1)),
                                      "provider": p.get("provider"), "package": p.get("package")} for p in ordered]})
    return {"rankings": rankings, "rejected": rejected, "eligible_count": len(accepted),
            "duplicate_receipt_ids": sorted(duplicate_ids)}


def benchmark_badge(
    entry: Mapping[str, Any], catalog: Mapping[str, Any] | None, *, now: datetime | None = None,
) -> dict[str, Any]:
    """Return a fail-closed badge decision for a market entry carrying a signed receipt.

    The receipt must be signed by a key listed in the already-verified catalog's
    benchmark_trusted_keys mapping, bind to the entry's manifest digest, and be
    valid for this host platform. Unsigned/legacy entries simply get no badge.
    """
    if not isinstance(catalog, Mapping):
        return {"eligible": False, "badge": False, "reasons": ["missing_catalog"], "coverage": None}
    roots = catalog.get("benchmark_trusted_keys")
    if not isinstance(roots, Mapping) or not roots:
        return {"eligible": False, "badge": False, "reasons": ["missing_benchmark_trust"], "coverage": None}
    receipt = entry.get("benchmark_receipt")
    expected_package = entry.get("package_manifest_sha256")
    if not isinstance(expected_package, str) or not expected_package:
        return {"eligible": False, "badge": False, "reasons": ["missing_entry_package_digest"], "coverage": None}
    return evaluate_receipt(
        receipt, trusted_keys={str(k): str(v) for k, v in roots.items()}, now=now,
        expected_package_sha256=expected_package, expected_platform=current_platform_tag(),
    )


_PUBLIC_FIELDS = (
    "receipt_id", "platform", "provider", "task_family", "suite", "execution", "warm_state",
    "sample_sha256", "raw_receipt_sha256", "denominator", "passed", "total", "attempts",
    "successes", "failures", "requests_budget", "requests_used", "issued_at", "valid_until",
)


def public_receipt(
    receipt: object,
    *,
    trusted_keys: Mapping[str, str],
    now: datetime | None = None,
    **expectations: object,
) -> dict[str, Any] | None:
    """Return a whitelisted, displayable receipt summary for an eligible score.

    Arbitrary extra payload keys (for example paths, notes or secrets) are never
    exposed to cards. Ineligible/tampered receipts return None.
    """
    decision = evaluate_receipt(receipt, trusted_keys=trusted_keys, now=now, **expectations)  # type: ignore[arg-type]
    raw_payload = decision["payload"]
    if not decision["eligible"] or not isinstance(raw_payload, Mapping):
        return None
    payload: Mapping[str, Any] = raw_payload
    raw_package = payload.get("package")
    package: Mapping[str, Any] = raw_package if isinstance(raw_package, Mapping) else {}
    return {
        **{name: payload.get(name) for name in _PUBLIC_FIELDS},
        "issuer": decision.get("issuer"),
        "package": {name: package.get(name) for name in ("name", "version", "sha256")},
        "coverage": decision["coverage"],
    }
