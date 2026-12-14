"""Only imaginary manifests; independent Cartesian control never calls the planner's scoring function."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from quote_demo import MAX_MINOR, preview, solve
from quote_sample import bind, data, ingest, money, unchanged
from run_quote_demo import compare_seeded


def test_cartesian_offers():
    assert compare_seeded()["budget_limited_unproven"] > 500


def test_shipping_not_monotone_and_old_plan_withdrawn(tmp_path):
    f = data()
    assert [int(row["total"]) for row in f.prices[97:101]] == [497000, 502000, 500000, 505000]
    cfg, a = ingest(tmp_path, f)
    _, b = ingest(tmp_path, f)
    f.prices[99].update(shipping="12000", total="512000")
    _, c = ingest(tmp_path, bind(f.terms, f.prices))
    (tmp_path / "quotes.json").unlink()
    (tmp_path / "manifest.json").unlink()
    before = unchanged(tmp_path)
    original, checked, revised = preview(cfg, a), preview(cfg, a, b), preview(cfg, a, c)
    assert original["archive_pair_verified"] and checked["archive_pair_verified"] and revised["archive_pair_verified"]
    assert original["units"] == 100 and original["total_minor"] == 500000
    assert checked["recheck"] == "same_valid_offers" and checked["witness"] == original["witness"]
    assert revised["recheck"] == "previous_withdrawn_recomputed" and revised["run"] == c
    assert revised["witness"][0]["quote_row"] == 98 and revised["units"] == 98 and revised["total_minor"] == 497000
    assert preview(cfg, a) == original and unchanged(tmp_path) == before
    assert preview(cfg, c, a)["status"] == "needs_review"
    assert preview(cfg, c, c)["status"] == "needs_review"
    assert not revised["purchase_authorized"] and revised["network_requests"] == revised["cart_changes"] == 0


def test_ties_quantity_then_cost_then_order_count():
    f = data((2, 1, 1), budget=100)
    for q, total in zip(f.prices, (60, 100, 50, 50), strict=True):
        money(q, total)
    result = solve(bind(f.terms, f.prices))
    assert result["units"] == 2 and result["total_minor"] == 100 and result["orders"] == 1
    money(f.prices[-1], 49)
    result = solve(bind(f.terms, f.prices))
    assert result["units"] == 2 and result["total_minor"] == 99 and result["orders"] == 2
    for shop in f.terms:
        shop["split"] = "no"
    result = solve(bind(f.terms, f.prices))
    assert result["units"] == 2 and result["total_minor"] == 100 and result["orders"] == 1


def test_pack_moq_purchase_cap_noservice_zero_stock_late_delivery():
    f = data((6, 2, 0, 1))
    f.terms[0].update(pack="2", min_packs="2", purchase_cap="5")
    f.terms[1]["status"] = "excluded_region"
    f.prices[-1]["eta"] = (f.cutoff + timedelta(days=8)).isoformat()
    r = solve(bind(f.terms, [f.prices[3], f.prices[-1]]))
    assert r["units"] == 4 and r["witness"][0]["packs"] == 2
    assert r["late_rows"] == [2] and r["quantity_proven"]


def test_opaque_gap_expired_and_limited_never_optimal():
    f = data()
    missing = solve(bind(f.terms, f.prices[:99]+f.prices[100:]))
    assert missing["units"] == 98 and missing["next_gap"] == ("seller-0", 100, "unquoted")
    assert missing["quantity_ceiling"] == 101 and not missing["quantity_proven"]
    f.prices[99]["expires"] = f.start.isoformat()
    expired = solve(bind(f.terms, f.prices))
    assert expired["status"] == "lower_bound_only" and expired["next_gap"] == ("seller-0", 100, "stale")
    limited = solve(f, max_work=1)
    assert limited["units"] == 1 and limited["search_cut"] and limited["quantity_gap"] == 100
    assert not (limited["quantity_proven"] or limited["min_price_proven"] or limited["fewest_orders_proven"])


def test_zero_gap_does_not_claim_ties():
    f = data((1, 1), split="no")
    r = solve(bind(f.terms, [f.prices[0]]))
    assert r["units"] == r["quantity_ceiling"] == 1
    assert r["status"] == "lower_bound_only" and not r["min_price_proven"] and not r["fewest_orders_proven"]


def test_local_discount_tax_freight_and_fee_once():
    f = data((1,), budget=100)
    f.prices[0].update(goods="100", tax="11", shipping="5", fee="4", discount="20", promotion="local:seller-0", total="100")
    r = solve(bind(f.terms, f.prices))
    assert r["total_minor"] == 100 and r["witness"][0]["minor"]["discount"] == 20
    f.terms[0]["budget"] = "99"
    r = solve(bind(f.terms, f.prices))
    assert r["units"] == r["orders"] == 0 and r["quantity_proven"]


@pytest.mark.parametrize("bad", [
    "missing_shipping", "missing_tax", "no_fee", "unknown_cost", "malformed", "no_stock", "negative", "fraction",
    "zero_pad", "public_price", "wrong_variant", "region", "currency", "shipping_omitted", "wrong_sum", "gross",
    "shared_coupon", "double_discount", "pool", "duplicate", "not_local", "infinite", "wrong_moq", "bool",
    "no_zone", "unknown_zone", "future", "expired_stock", "late_deadline", "pack_zero", "cost_too_high",
])
def test_bad_tables_rejected_not_free(bad):
    f = data((2, 1))
    t, q = f.terms[0], f.prices[0]
    if bad == "missing_shipping":
        q.pop("shipping")
    elif bad == "missing_tax":
        q.pop("tax")
    elif bad == "no_fee":
        q.pop("fee")
    elif bad == "unknown_cost":
        q["shipping"] = "unknown"
    elif bad == "malformed":
        q["total"] = "1e4"
    elif bad == "no_stock":
        t["stock"] = "3.5"
    elif bad == "negative":
        q["tax"] = "-100"
    elif bad == "fraction":
        q["goods"] = "3.40"
    elif bad == "zero_pad":
        q["fee"] = "00"
    elif bad == "public_price":
        q["buyer"] = "members"
    elif bad == "wrong_variant":
        q["variant"] = "other"
    elif bad == "region":
        q["region"] = "CN-BJ"
    elif bad == "currency":
        q["currency"] = "USD"
    elif bad == "shipping_omitted":
        q["tax_mode"] = "tax_included"
    elif bad == "wrong_sum":
        q["total"] = "1"
    elif bad == "gross":
        q.update(goods=str(MAX_MINOR), tax="1", fee="0", shipping="0", discount="1", promotion="local:seller-0",
                 total=str(MAX_MINOR))
    elif bad == "shared_coupon":
        q.update(discount="1", promotion="all-stores", total=str(int(q["total"])-1))
    elif bad == "double_discount":
        q["discounts"] = "stack"
    elif bad == "pool":
        t["pool"] = f.terms[1]["pool"]
    elif bad == "duplicate":
        f.prices.append(q.copy())
    elif bad == "not_local":
        t["stock_model"] = "shared"
    elif bad == "infinite":
        q["tax"] = "NaN"
    elif bad == "wrong_moq":
        t["min_packs"] = "2"
    elif bad == "bool":
        q["tax"] = True
    elif bad == "no_zone":
        q["quoted_at"] = "2020-01-01T00:00:00"
    elif bad == "unknown_zone":
        q["quoted_at"] = "2020-01-01T00:00:00-00:00"
    elif bad == "future":
        q["quoted_at"] = (f.cutoff + timedelta(seconds=30)).isoformat()
    elif bad == "expired_stock":
        t["stock_until"] = f.start.isoformat()
    elif bad == "late_deadline":
        t["deliver_by"] = f.start.isoformat()
    elif bad == "pack_zero":
        t["pack"] = "0"
    else:
        q["total"] = str(MAX_MINOR + 1)
    with pytest.raises(ValueError):
        solve(bind(f.terms, f.prices))


@pytest.mark.parametrize("fault", [
    "missing_fee", "binding", "garbled_archive", "receipt", "cancelled", "missing_commit",
    "backdate", "no_finish", "wrong_setup", "export_before_approval",
])
def test_real_host_evidence_not_current_bytes(tmp_path, fault):
    f = data((2, 2))
    if fault == "missing_fee":
        f.prices[0].pop("fee")
    if fault == "binding":
        f.prices[0]["manifest_sha256"] = "b"*64
    cfg, run = ingest(tmp_path, f)
    with closing(sqlite3.connect(tmp_path / "work/state.sqlite3")) as db, db:
        if fault == "garbled_archive":
            Path(db.execute("SELECT raw_path FROM responses WHERE run_id=? LIMIT 1", (run,)).fetchone()[0]).write_bytes(b"[]")
        elif fault == "receipt":
            db.execute("DELETE FROM stage_checkpoints WHERE run_id=? AND stage='record_observation'", (run,))
        elif fault == "cancelled":
            db.execute("UPDATE runs SET status='cancelled' WHERE run_id=?", (run,))
        elif fault == "missing_commit":
            db.execute("DELETE FROM export_commits WHERE run_id=?", (run,))
        elif fault == "backdate":
            db.execute("UPDATE runs SET finished_at=started_at WHERE run_id=?", (run,))
        elif fault == "no_finish":
            db.execute("DELETE FROM run_state_events WHERE run_id=? AND reason='finish'", (run,))
        elif fault == "wrong_setup":
            db.execute("UPDATE stage_checkpoints SET updated_at=(SELECT finished_at FROM runs WHERE run_id=?) "
                       "WHERE stage='setup' AND run_id=?", (run,run))
        elif fault == "export_before_approval":
            db.execute("UPDATE stage_checkpoints SET updated_at=(SELECT started_at FROM runs WHERE run_id=?) "
                       "WHERE stage='export' AND run_id=?", (run,run))
    before = unchanged(tmp_path)
    report = preview(cfg, run)
    assert not report["archive_pair_verified"]
    assert report["status"] == "needs_review" and not report["quantity_proven"] and report["witness"] == []
    assert unchanged(tmp_path) == before
