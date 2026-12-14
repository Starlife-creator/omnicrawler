"""Uninstalled offline evidence experiment. No site, cart, order, active quote or host CLI integration."""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from omnicrawler.services.column_preview import _column_snapshot
from omnicrawler.services.delivery_branches import _check_parent
from omnicrawler.services.delivery_bundle import _run_receipt
from omnicrawler.services.delivery_views import load_unique_json
from omnicrawler.services.paired_evidence import read_local_snapshot
from omnicrawler.state.field_observations import field_instant
from omnicrawler.templates.formal_capture import load_public_config

MAX_MINOR = 9_999_999_999
MAX_WORK = 2_000_000
COMMON = {"case", "sku", "variant", "region", "buyer", "currency", "tax_mode"}
REQUEST = COMMON | {"budget", "split", "deliver_by", "stock_model", "discount_model"}
SHOP = REQUEST | {"shop", "pool", "status", "stock", "purchase_cap", "pack", "min_packs", "stock_at", "stock_until"}
COST = ("goods", "tax", "shipping", "fee", "discount", "total")
QUOTE = COMMON | set(COST) | {"manifest_sha256", "shop", "quote", "qty", "quoted_at", "expires", "eta", "promotion"}
FLAGS = {"profile": "synthetic_independent_quotes_v1", "source_authenticated": False,
         "universe": "declared_local_shops_only", "network_requests": 0, "purchase_authorized": False,
         "cart_changes": 0, "orders_placed": 0, "official_feature": False}
_CLOCK = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
                    r"(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))")


def local_task():
    """The only task profile for this example; fixed files and no external services."""
    return {
        "project": {"name": "QuoteDemo", "workspace": "work", "task_id": "quote-prototype", "root": "."},
        "plugins": {"paths": [], "enabled_market_plugins": []},
        "ai": {"mode": "disabled"},
        "source": {"kind": "file", "local_files": ["manifest.json", "quotes.json"]},
        "crawl": {"max_pages": 2, "max_depth": 0, "concurrency": 1},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {}},
        "updates": {"enabled": True, "revisit_completed": True, "use_conditional_requests": False, "coverage": "observations"},
        "incremental": {"archive_raw": True, "skip_unchanged": False}, "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }


def require(ok):
    if not ok:
        raise ValueError("unverified or out of scope")


def clock(token):
    require(isinstance(token, str) and _CLOCK.fullmatch(token))
    return field_instant(token)


def bounded(raw, maximum=MAX_MINOR, minimum=0):
    require(isinstance(raw, str) and re.fullmatch(r"0|[1-9][0-9]{0,9}", raw))
    n = int(raw)
    require(minimum <= n <= maximum)
    return n


def code(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", value)
            and value not in {"unknown", "null", "none", "na", "all", "tbd"})
    return value


def _search(offers, budget, split, max_work, deadline=None):
    """Unpruned explicit quantities; dominance only at identical quantity after consuming each pool."""
    require(type(max_work) is int and 1 <= max_work <= MAX_WORK)
    # For each reachable quantity keep its cheapest plan, then least orders; input row breaks exact ties.
    states: dict[int, tuple[int, int, tuple[int, ...]]] = {0: (0, 0, ())}
    work = 0
    cut = False
    for shop in sorted(offers):
        following = states.copy()  # skip this shop
        for units, (cost, orders, witness) in states.items():
            if not split and orders:
                continue
            for number, amount, ordinal in offers[shop]:
                if work == max_work:
                    cut = True
                    break
                if deadline is not None and work % 1024 == 0 and monotonic() >= deadline:
                    raise TimeoutError
                work += 1
                if amount > budget - cost:
                    continue  # never break: a larger order might include free shipping
                qty = units + number
                plan = (cost + amount, orders + 1, (*witness, ordinal))
                if qty not in following or plan < following[qty]:
                    following[qty] = plan
            if cut:
                break
        states = following
        if cut:
            break
    best = max(states)
    return best, states[best], work, cut


@dataclass(frozen=True)
class Frame:
    terms: list[dict[str, str]]
    prices: list[dict[str, str]]
    manifest_hash: str
    quote_hash: str
    start: datetime
    roster_time: datetime
    quote_time: datetime
    cutoff: datetime
    run_id: str


def solve(frame, max_work=MAX_WORK, *, local_archive=False, stop_at=None):
    terms, prices = frame.terms, frame.prices
    require(1 <= len(terms) <= 8 and 1 <= len(prices) <= 2000)
    require(frame.start <= frame.roster_time <= frame.cutoff and frame.start <= frame.quote_time <= frame.cutoff)
    request = {k: terms[0][k] for k in REQUEST}
    if local_archive:
        require(request["case"] == "local_quotes_v1" and request["buyer"] == "public")
        code(request["sku"])
        code(request["variant"])
    else:
        require(request["case"] == "synthetic_v1" and request["sku"] == "demo_piece"
                and request["variant"] == "standard" and request["buyer"] == "demo_public")
    require(request["region"] == "CN-SH" and request["currency"] == "CNY" and request["tax_mode"] == "exclusive_add_once"
            and request["split"] in ("yes", "no") and request["stock_model"] == "independent_one_order_per_shop"
            and request["discount_model"] == "local_only_no_stacking")
    budget, split, deadline = bounded(request["budget"]), request["split"] == "yes", clock(request["deliver_by"])
    require(frame.cutoff < deadline)
    shops, pools, allowed = {}, set(), {}
    for line, t in enumerate(terms, 1):
        require(t.keys() == SHOP and all(t[k] == v for k, v in request.items()))
        shop, pool = code(t["shop"]), code(t["pool"])
        require(shop not in shops and pool not in pools and t["status"] in ("served", "excluded_region"))
        require(clock(t["stock_at"]) <= frame.roster_time <= frame.cutoff < clock(t["stock_until"]))
        pools.add(pool)
        stock, cap = bounded(t["stock"], 250), bounded(t["purchase_cap"], 250)
        pack, minimum = bounded(t["pack"], 250, 1), bounded(t["min_packs"], 250, 1)
        shops[shop] = (t, line)
        allowed[shop] = (set(range(pack * minimum, min(stock, cap) + 1, pack))
                         if t["status"] == "served" else set())
    caps = [max(qty, default=0) for qty in allowed.values()]
    upper = sum(caps) if split else max(caps)
    observations, quote_ids, excluded, gaps = {}, set(), [], []
    options: dict[str, list[tuple[int, int, int]]] = {shop: [] for shop in shops}
    for ordinal, q in enumerate(prices, 1):
        require(q.keys() == QUOTE and q["manifest_sha256"] == frame.manifest_hash
                and all(q[k] == request[k] for k in COMMON))
        shop, qty, quote = code(q["shop"]), bounded(q["qty"], 250, 1), code(q["quote"])
        key = (shop, qty)
        require(qty in allowed[shop] and key not in observations and quote not in quote_ids)
        observations[key] = ordinal
        quote_ids.add(quote)
        goods, tax, shipping, fee, discount, total = (bounded(q[k]) for k in COST)
        gross = goods + tax + shipping + fee
        require(gross <= MAX_MINOR and discount <= goods and gross - discount == total
                and q["promotion"] == ("local:" + shop if discount else "none"))
        at, expires, eta = clock(q["quoted_at"]), clock(q["expires"]), clock(q["eta"])
        require(at <= frame.quote_time and at < expires and at <= eta)
        if expires <= frame.cutoff or eta <= frame.cutoff:
            gaps.append((shop, qty, "stale"))
        elif eta > deadline:
            excluded.append(ordinal)
        else:
            options[shop].append((qty, total, ordinal))
    for shop, domain in allowed.items():
        gaps.extend((shop, n, "unquoted") for n in sorted(domain) if (shop, n) not in observations)
    count, (total, orders, selected), work, stopped = _search(options, budget, split, max_work, stop_at)
    exact = not gaps and not stopped
    # Even a zero quantity gap does not settle price/order ties if a branch is still open.
    evidence = []
    for position in selected:
        q = prices[position - 1]
        t, line = shops[q["shop"]]
        evidence.append({"quote_row": position, "shop_row": line, "shop": t["shop"], "quote": q["quote"],
                         "quantity": int(q["qty"]), "packs": int(q["qty"]) // int(t["pack"]),
                         "inventory": int(t["stock"]), "limit": int(t["purchase_cap"]),
                         "minor": {name: int(q[name]) for name in COST}, "quoted_at": q["quoted_at"],
                         "eta": q["eta"], "valid_until": min(clock(q["expires"]), clock(t["stock_until"])).isoformat()})
    require(sum(x["quantity"] for x in evidence) == count and sum(x["minor"]["total"] for x in evidence) == total
            and len({x["shop"] for x in evidence}) == orders and total <= budget)
    return {**FLAGS, "profile": ("local_quotes_v1" if local_archive else FLAGS["profile"]),
            "archive_pair_verified": False, "status": "finite_optimum" if exact else "lower_bound_only",
            "as_of": frame.cutoff.isoformat(), "run": frame.run_id, "request": request,
            "manifest_sha256": frame.manifest_hash, "quotes_sha256": frame.quote_hash,
            "units": count, "total_minor": total, "orders": orders, "witness": evidence,
            "quantity_ceiling": count if exact else upper, "quantity_gap": 0 if exact else upper - count,
            "quantity_proven": exact, "min_price_proven": exact, "fewest_orders_proven": exact,
            "open_quotes": len(gaps), "next_gap": gaps[0] if gaps else None,
            "search_cut": stopped, "transitions": work, "late_rows": excluded}


def _frame(config, db, run):
    local = config.section("source")
    require(config.section("project").get("task_id") == "quote-prototype"
            and local["local_files"] == ["manifest.json", "quotes.json"]
            and not local.get("seeds") and _check_parent(db, config, run) == "matched_setup")
    manifest, quotes, done, msha, qsha = read_local_snapshot(config, db, run, (1, 2))
    start, status, summary = db.execute(
        "SELECT started_at,status,summary_json FROM runs WHERE run_id=?", (run,)).fetchone()
    require(_run_receipt(status, run, summary)["coverage"] != "partial")
    timestamps = dict(db.execute("SELECT url,fetched_at FROM responses WHERE run_id=?", (run,)))
    stamp = [clock(timestamps[(config.path.parent / name).as_uri()]) for name in local["local_files"]]
    begin, end = db.execute("SELECT from_state,to_state,reason,details_json,created_at FROM run_state_events "
                            "WHERE run_id=? ORDER BY id LIMIT 3", (run,))
    require(begin[:4] == ("pending", "running", "start", "{}") and end[:4] == ("running", "succeeded", "finish", summary))
    delivery, setup = db.execute("SELECT stage,idempotency_key,updated_at,payload_json FROM stage_checkpoints "
                                 "WHERE run_id=? AND status='succeeded' AND stage IN ('setup','export') "
                                 "ORDER BY stage LIMIT 3", (run,))
    require(delivery[:2] == ("export", "step:delivery") and setup[:2] == ("setup", "setup"))
    step = load_unique_json(delivery[3])
    require(step["step_id"] == "export:delivery" and step["records"] == len(manifest) + len(quotes))
    order = [clock(start), clock(begin[4]), clock(setup[2]), min(stamp), max(stamp), clock(step["started_at"]),
             clock(step["finished_at"]), clock(delivery[2]), clock(done), clock(end[4]), datetime.now(UTC)]
    require(order == sorted(order))
    return Frame(manifest, quotes, msha, qsha, clock(start), stamp[0], stamp[1], clock(end[4]), run)


def preview(config_path: Path, run_id: str, second_run: str | None = None, *, max_work=MAX_WORK):
    """Display only evidence within the explicit historical window; never treat as current shopping advice."""
    try:
        config = load_public_config(config_path)
        with _column_snapshot(config) as db:
            first = _frame(config, db, run_id)
            candidate = solve(first, max_work)
            if second_run is None:
                result = {**candidate, "recheck": "not_performed"}
            else:
                latest = _frame(config, db, second_run)
                require(first.cutoff < latest.start and first.run_id != latest.run_id)
                result = solve(latest, max_work)
                require(candidate["request"] == result["request"]
                        and {r["shop"] for r in first.terms} == {r["shop"] for r in latest.terms})
                identical = (first.manifest_hash, first.quote_hash) == (latest.manifest_hash, latest.quote_hash)
                result.update(prior_run=first.run_id, recheck=("same_valid_offers"
                              if identical and result["quantity_proven"] else "previous_withdrawn_recomputed"))
        return {**result, "archive_pair_verified": True}
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError, AttributeError, RuntimeError, OverflowError):
        return {**FLAGS, "archive_pair_verified": False, "status": "needs_review", "recheck": "not_verified", "quantity_proven": False,
                "min_price_proven": False, "fewest_orders_proven": False, "witness": []}
