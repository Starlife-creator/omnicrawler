"""Offline comparison of declared seed memberships. No runtime policy or execution authority."""

from __future__ import annotations

from itertools import combinations
from math import comb
from typing import Any

from .coverage_inputs import CoverageModel, read_coverage_inputs

_EXACT_LIMIT = 4096


def _union(model: CoverageModel, slots: tuple[int, ...]) -> int:
    covered = 0
    for slot in slots:
        covered |= model.candidates[slot]
    return covered


def _weight(model: CoverageModel, mask: int) -> int:
    return sum(weight for i, weight in enumerate(model.weights) if mask & (1 << i))


def _meets(model: CoverageModel, mask: int) -> bool:
    return all((mask & members).bit_count() >= floor for members, floor in model.groups)


def _exact(model: CoverageModel) -> tuple[int, ...] | None:
    # All costs are one and all weights nonnegative. Extending a feasible set to
    # the full budget cannot hurt. Combinations visit original slots in tie order.
    best, score = None, -1
    for slots in combinations(range(len(model.candidates)), model.budget):
        mask = _union(model, slots)
        if _meets(model, mask) and (value := _weight(model, mask)) > score:
            best, score = slots, value
    return best


def _disjoint(model: CoverageModel) -> bool:
    seen = 0
    for mask in model.candidates:
        if mask & seen or not any(mask & members == mask for members, _ in model.groups):
            return False
        seen |= mask
    return all(weight == 1 for weight in model.weights)


def _prefix(model: CoverageModel) -> tuple[int, ...] | None:
    # Only disjoint, single-group pages of unit-weight members reach here.
    # In each group the largest r pages dominate any r pages. Their shortest
    # qualifying prefix is mandatory up to exchanges; fill spare slots by gain.
    pages = model.candidates
    order = sorted(range(len(pages)), key=lambda slot: -pages[slot].bit_count())
    chosen: set[int] = set()
    for members, floor in model.groups:
        missing = floor
        for slot in order:
            if missing <= 0:
                break
            if pages[slot] & members:
                chosen.add(slot)
                missing -= pages[slot].bit_count()
        if missing > 0 or len(chosen) > model.budget:
            return None
    for slot in order:
        if len(chosen) == model.budget:
            break
        chosen.add(slot)
    return tuple(sorted(chosen))


def _witness(model: CoverageModel, slots: tuple[int, ...]) -> dict[str, Any]:
    mask = _union(model, slots)
    groups = []
    for number, (members, floor) in enumerate(model.groups, start=1):
        covered, size = (mask & members).bit_count(), members.bit_count()
        groups.append({"group_slot": number, "covered": covered, "size": size, "floor": floor,
                       "meets_floor": covered >= floor, "fraction": covered / size})
    return {
        "slots": [slot + 1 for slot in slots], "distinct_members": mask.bit_count(),
        "weight": _weight(model, mask), "meets_floors": _meets(model, mask),
        "groups": groups, "minimum_fraction": min(group["fraction"] for group in groups),
    }


def preview_coverage(config: str, manifest: str) -> dict[str, Any]:
    model = read_coverage_inputs(config, manifest)
    report: dict[str, Any] = {
        "kind": "declared_coverage_preview", "units": "coordinator_submission",
        "budget": model.budget, "method": None, "fifo": None, "recommendation": None,
        "observed_members": None, "site_coverage": None, "successful_requests": None,
        "execution_authorized": False, "changes_run_order": False, "network_requests": 0,
        "note": "仅按单快照声明预估新任务提交，不计 robots、重试、流量或费用；"
                "不是实际成功数、站点覆盖率或调度指令。成员变化、失败或资源限制会使实测不同。",
    }
    if not model.unit_cost:
        return {**report, "status": "unsupported", "reason": "non_unit_cost"}
    if not model.groups:
        return {**report, "status": "unknown", "reason": "missing_roster"}

    report["fifo"] = _witness(model, tuple(range(model.budget)))
    n = len(model.candidates)
    if comb(n, model.budget) <= _EXACT_LIMIT:
        report["method"] = "exact_subsets"
        slots = _exact(model)
    elif _disjoint(model):
        report["method"] = "disjoint_prefix"
        slots = _prefix(model)
    elif not _meets(model, _union(model, tuple(range(n)))):
        return {**report, "method": "full_union_bound", "status": "infeasible_model"}
    else:
        return {**report, "status": "unproven", "reason": "outside_exact_model"}
    if slots is None:
        return {**report, "status": "infeasible_model"}
    return {**report, "status": "predicted", "recommendation": _witness(model, slots)}
