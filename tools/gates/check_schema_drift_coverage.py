"""Check that registered contracts select working semantic drift predicates."""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def main() -> int:
    from omnicrawler.quality.schema_registry import DRIFT_KINDS, contract_drift_kinds, production_registry
    from omnicrawler.quality.semantic_changes import DRIFT_CHECKS, DRIFT_MIN_RECORDS, detect_semantic_drift

    contracts = production_registry().contracts()
    problems = []
    if not contracts:
        problems.append("No registered field contracts")
    for contract in contracts:
        kinds = contract_drift_kinds(contract)
        if not kinds or set(kinds) - DRIFT_CHECKS.keys():
            problems.append(f"{contract.dataset}/{contract.version} has no valid drift predicate")

    count = DRIFT_MIN_RECORDS
    samples = {
        "enum_set": (["old"] * count, ["new"] * count),
        "null_rate": (["present"] * count, [None] * count),
        "magnitude": ([2] * count, [200] * count),
    }
    if set(samples) != set(DRIFT_KINDS) or set(samples) != DRIFT_CHECKS.keys():
        problems.append("Declared, implemented and exercised drift predicates differ")
    for kind in DRIFT_CHECKS.keys() & samples.keys():
        baseline, changed = samples[kind]
        before = {"probe": baseline}
        control = detect_semantic_drift(before, before, kinds=(kind,))
        detected = detect_semantic_drift(before, {"probe": changed}, kinds=(kind,))
        if control or len(detected) != 1 or detected[0].kind != kind:
            problems.append(f"{kind} does not distinguish unchanged and changed samples")

    for problem in problems:
        print(f"[FAIL] {problem}")
    if not problems:
        print(f"[OK] Schema drift coverage for {len(contracts)} registered contracts")
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
