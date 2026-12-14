"""Fixtures, not offers. Runs only two adjacent JSON files through the stock host in temporary workspaces."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from quote_demo import COMMON, Frame, require

from omnicrawler.services.application_service import ApplicationService


def encode(rows):
    return json.dumps(rows, separators=(",", ":"), sort_keys=True).encode()


def sha(rows):
    return hashlib.sha256(encode(rows)).hexdigest()


def data(capacities=(101,), *, split="yes", budget=500000):
    now = datetime.now(UTC)
    request = {"case": "synthetic_v1", "sku": "demo_piece", "variant": "standard", "region": "CN-SH",
               "buyer": "demo_public", "currency": "CNY", "tax_mode": "exclusive_add_once", "split": split,
               "budget": str(budget), "stock_model": "independent_one_order_per_shop",
               "discount_model": "local_only_no_stacking", "deliver_by": (now + timedelta(days=7)).isoformat()}
    shops = [{**request, "shop": f"seller-{i}", "pool": f"inventory-{i}", "status": "served",
              "stock": str(n), "purchase_cap": str(n), "pack": "1", "min_packs": "1",
              "stock_at": (now - timedelta(hours=1)).isoformat(), "stock_until": (now + timedelta(days=1)).isoformat()}
             for i, n in enumerate(capacities)]
    prices = []
    for shop in shops:
        for n in range(1, int(shop["stock"])+1):
            ship = 7000 if n < 100 else 0
            q = {k: request[k] for k in COMMON}
            q.update(manifest_sha256=sha(shops), shop=shop["shop"], quote=f'{shop["shop"]}-q{n}', qty=str(n),
                     quoted_at=(now - timedelta(minutes=15)).isoformat(), expires=(now + timedelta(hours=1)).isoformat(),
                     eta=(now + timedelta(days=2)).isoformat(), promotion="none",
                     goods=str(n*4800), tax=str(n*180), shipping=str(ship), fee=str(n*20),
                     discount="0", total=str(n*5000+ship))
            prices.append(q)
    return bind(shops, prices)


def bind(shops, quotes):
    now = datetime.now(UTC)
    msha = sha(shops)
    for q in quotes:
        q["manifest_sha256"] = msha
    return Frame(shops, quotes, msha, sha(quotes), now, now, now, now, "fixture")


def money(q, amount):
    q.update(goods=str(amount), tax="0", shipping="0", fee="0", discount="0", total=str(amount))


def ingest(root: Path, frame):
    cfg = root / "demo.yaml"
    if not cfg.exists():
        cfg.write_text(json.dumps({
            "project": {"name": "QuoteDemo", "workspace": "work", "task_id": "quote-prototype", "root": "."},
            "plugins": {"paths": [], "enabled_market_plugins": []},
            "ai": {"mode": "disabled"},
            "source": {"kind": "file", "local_files": ["manifest.json", "quotes.json"]},
            "crawl": {"max_pages": 2, "max_depth": 0, "concurrency": 1},
            "extract": {"mode": "json", "item_path": "$[*]", "fields": {}},
            "updates": {"enabled": True, "revisit_completed": True, "use_conditional_requests": False, "coverage": "observations"},
            "incremental": {"archive_raw": True, "skip_unchanged": False}, "outputs": {"jsonl": True, "csv": False, "xlsx": False},
        }), encoding="utf-8")
    for target, rows in (("manifest.json", frame.terms), ("quotes.json", frame.prices)):
        (root / target).write_bytes(encode(rows))
    result = ApplicationService(cfg).run()
    require(result["status"] == "succeeded" and result["responses"] == 2
            and result["records"] == len(frame.terms) + len(frame.prices))
    return cfg, result["run_id"]


def unchanged(root: Path):
    return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}
