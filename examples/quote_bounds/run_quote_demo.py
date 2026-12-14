"""Local fixed inputs only. Compare the planner to independent Cartesian enumeration; no order is sent."""
from __future__ import annotations

import itertools
import json
import os
import random
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from quote_demo import preview, require, solve
from quote_sample import bind, data, ingest, money, unchanged


def oracle(tables, budget, split):
    """Tables of explicit all-in integer costs, 1..stock; choose zero OR one quantity at each shop."""
    best = (0, 0, 0)
    visited = 0
    for choices in itertools.product(*(range(len(t) + 1) for t in tables)):
        visited += 1
        count = sum(bool(k) for k in choices)
        if count > 1 and not split:
            continue
        cost = sum(t[q-1] for q, t in zip(choices, tables, strict=True) if q)
        if cost <= budget:
            best = max(best, (sum(choices), -cost, -count))
    return (best[0], -best[1], -best[2]), visited


def compare_seeded(n=600):
    rng = random.Random(20261214)
    visits = unresolved = 0
    for _ in range(n):
        budgets = rng.randint(0, 40)
        split = rng.choice([True, False])
        caps = [rng.randint(0, 6) for _ in range(rng.randint(1, 5))]
        if not any(caps):
            caps[0] = 1
        tables = [[rng.randint(0, 36) for _ in range(k)] for k in caps]
        frame = data(caps, budget=budgets, split="yes" if split else "no")
        for quote, cost in zip(frame.prices, itertools.chain.from_iterable(tables), strict=True):
            money(quote, cost)
        frame = bind(frame.terms, frame.prices)
        expected, probes = oracle(tables, budgets, split)
        visits += probes
        actual = solve(frame)
        require((actual["units"], actual["total_minor"], actual["orders"]) == expected)
        require(actual["status"] == "finite_optimum" and actual["quantity_gap"] == 0)
        require(actual["min_price_proven"] and actual["fewest_orders_proven"])
        cutoff = solve(frame, max_work=1)
        require(cutoff["units"] <= expected[0] <= cutoff["quantity_ceiling"])
        if cutoff["search_cut"]:
            require(cutoff["status"] == "lower_bound_only" and not cutoff["min_price_proven"])
            unresolved += 1
    return {"cases": n, "integer_combinations": visits, "budget_limited_unproven": unresolved}


def measure():
    start = perf_counter()
    tally = compare_seeded()
    tally["elapsed_seconds"] = round(perf_counter() - start, 3)
    with TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        sample = data()
        before_raw = [int(q["total"]) for q in sample.prices]
        start = perf_counter()
        cfg, a = ingest(root, sample)
        _, b = ingest(root, sample)
        sample.prices[99].update(shipping="12000", total="512000")
        _, c = ingest(root, bind(sample.terms, sample.prices))
        after_raw = [int(q["total"]) for q in sample.prices]
        deliveries = round(perf_counter() - start, 3)
        before = unchanged(root)
        start = perf_counter()
        results = [preview(cfg, a), preview(cfg, a, b), preview(cfg, a, c)]
        seconds = round(perf_counter() - start, 3)
        require(before == unchanged(root))
        for report, amounts in zip(results, (before_raw, before_raw, after_raw), strict=True):
            expected, _ = oracle([amounts], 500000, True)
            require(report["archive_pair_verified"] and (report["units"], report["total_minor"], report["orders"]) == expected)
        require(results[1]["recheck"] == "same_valid_offers"
                and results[2]["recheck"] == "previous_withdrawn_recomputed")
        return {"synthetic_only": True, "not_product_or_market_plugin": True,
                "host_local_runs": 3, "local_responses": 6, "records_per_run": 102, "network": 0,
                "host_run_seconds": deliveries, "previews_seconds": seconds, "workspace_changed_by_previews": False,
                "original_inclusive_totals_minor_98_to_101": before_raw[97:101],
                "rechecked_inclusive_totals_minor_98_to_101": after_raw[97:101],
                "cartesian_check": tally, "local_receipt_results": results}


if __name__ == "__main__":
    with TemporaryDirectory() as runtime:
        for variable in ("OMNICRAWL_INSTALL_ROOT", "LOCALAPPDATA", "XDG_DATA_HOME"):
            os.environ[variable] = runtime
        print(json.dumps(measure(), indent=2, ensure_ascii=False, sort_keys=True))
