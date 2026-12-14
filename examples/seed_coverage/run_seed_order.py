"""Explicit, new-directory-only run of a bounded, declared seed selection.

No prior state, no extra request path. Keep the approved files in a private, quiescent local directory.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import sqlite3
import sys
from contextlib import redirect_stdout
from copy import deepcopy
from math import comb
from pathlib import Path
from typing import Any

import yaml

from omnicrawler.commands import run_task
from omnicrawler.core.config import AppConfig, load_config, validate_config
from omnicrawler.core.errors import OmniCrawlError
from omnicrawler.core.models import CrawlRequest
from omnicrawler.core.utils import user_agent
from omnicrawler.pipeline_ops.plan_compiler import compile_task_plan
from omnicrawler.pipeline_ops.task_ir import TaskIR
from omnicrawler.services.column_preview import _column_snapshot
from omnicrawler.services.coverage_inputs import _literal, _LiteralTask, _manifest, _read, _task
from omnicrawler.services.coverage_preview import _EXACT_LIMIT, _disjoint, _exact, _prefix, _witness
from omnicrawler.services.delivery_views import load_unique_json
from omnicrawler.services.revision_materials import _require_local, read_local_input
from omnicrawler.sources.sources import GenericSource


def _check(ok: Any) -> None:
    if not ok:
        raise ValueError("无法核对完整声明、执行范围或交付，未按预估报告实绩")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(obj: Any) -> bytes:
    return json.dumps(obj, allow_nan=False, separators=(",", ":"), ensure_ascii=False).encode()


def _new(path: Path, data: bytes) -> None:
    with path.open("xb") as handle:
        handle.write(data)


def _selection(job: dict, manifest: dict) -> tuple[tuple[int, ...], dict]:
    # Require these exact execution fields in addition to the offline model's allowlist.
    _literal(job)
    view = deepcopy(job)
    k = view["crawl"]["max_requests"]
    _check(type(k) is int and k == view["crawl"]["max_pages"] and k <= len(view["source"]["seeds"]))
    _check(view["project"].pop("root") == "." and view["project"]["workspace"] == "work")
    _check(view["http"].pop("user_agent") == user_agent(profile="polite_bot"))
    _check(view["egress"].pop("maximum_requests") == k + 1)
    _check(view["egress"]["allowed_schemes"] == ["https"] and view["egress"]["allowed_ports"] == [443])
    outputs = view.pop("outputs")
    _check(outputs == {"jsonl": True, "csv": True, "xlsx": False} and all(type(v) is bool for v in outputs.values()))
    model = _manifest(manifest, *_task(view))
    _check("https://" + view["egress"]["allowed_domains"][0] + "/robots.txt" not in view["source"]["seeds"])
    _check(model.unit_cost and model.groups and all(floor > 0 for _, floor in model.groups))
    _check(manifest["field"] not in {"record_id", "record_type", "source_url", "created_at", "run_id"})
    n = len(model.candidates)
    if comb(n, k) <= _EXACT_LIMIT:
        chosen = _exact(model)
    elif _disjoint(model):
        chosen = _prefix(model)
    else:
        raise ValueError("这组声明不在可核验的选择范围内")
    if chosen is None:
        raise ValueError("声明预算不足以同时满足各组下限")
    order = chosen + tuple(i for i in range(n) if i not in chosen)
    return order, {"budget": k, "unit": "coordinator_submission", "egress_limit": k + 1,
                   "fifo": _witness(model, tuple(range(k))), "predicted": _witness(model, chosen),
                   "queue_slots": [i + 1 for i in order]}


def _verify_options(cfg: AppConfig, expected: dict, root: Path) -> str:
    _check(cfg.root == root and cfg.workspace == root / "work" and cfg.raw == expected and not cfg.trial)
    _check(not validate_config(cfg, strict=True)[0] and not run_task._unresolved_placeholders(cfg.raw))
    seeds = GenericSource(cfg).seed()
    _check([r.url for r in seeds] == expected["source"]["seeds"])
    _check(all(r.fingerprint == CrawlRequest(r.url).fingerprint and r.priority == r.depth == 0
               and not r.render for r in seeds))
    plan = compile_task_plan(TaskIR.from_config(cfg.raw))
    _check(not plan.conflicts)
    return plan.plan_hash


def _requests(cfg: AppConfig, result: dict, k: int) -> dict:
    audit = result["egress_audit"]
    log = cfg.workspace / "logs/egress-audit.jsonl"
    _check(audit["enabled"] and audit["write_failures"] == 0 and Path(audit["path"]) == log)
    _check(not log.with_suffix(".jsonl.1").exists())
    events = [load_unique_json(line) for line in read_local_input(log, 2 << 20).splitlines()]
    primary = cfg.section("source")["seeds"][:k]
    robots = "https://" + cfg.section("egress")["allowed_domains"][0] + "/robots.txt"
    authorized = [e for e in events if e["event"] == "authorized"]
    _check(len(authorized) <= k + 1 and not any(e.get("credential_headers") for e in authorized))
    main = [e["url"] for e in authorized if e["purpose"] == "fetch"]
    robot = [e["url"] for e in authorized if e["purpose"] == "robots"]
    _check(len(main) + len(robot) == len(authorized) and robot in ([], [robots]))
    _check(len(set(main)) == len(main) and set(main).issubset(primary))
    replies = [e["url"] for e in events if e["event"] == "response"]
    _check(len(set(replies)) == len(replies) and set(replies).issubset(main + robot))
    return {"authorized_main": len(main), "authorized_robots": len(robot), "authorized_total": len(authorized),
            "audit_response_main": sum(url != robots for url in replies), "audit_response_robots": replies.count(robots),
            "audit_response_total": len(replies)}


def _delivery(cfg: AppConfig, result: dict, manifest: dict, k: int) -> dict:
    run = result["run_id"]
    files = result["export"]
    output = cfg.workspace / "output"
    _check(files["run_id"] == run and files.get("delivery_outcome", {}).get("status", "succeeded") == "succeeded")
    _check(files["records"] == result["records"] <= k * 64)
    submissions = files["delivery"]["submission_budget"]
    _check(submissions["submitted"] == submissions["maximum"] == k and submissions["by_role"] == {"seed": k})
    _check(not submissions["interrupted"])
    field = manifest["field"]
    ids = {}
    urls = cfg.section("source")["seeds"]
    with _column_snapshot(cfg) as db:
        status = db.execute("SELECT status FROM runs WHERE run_id=?", (run,)).fetchone()
        _check(status and status[0] == result["status"])
        front = db.execute("SELECT url,fingerprint,priority,depth,status FROM frontier ORDER BY id LIMIT 97").fetchall()
        _check([f[0] for f in front] == urls)
        for index, (url, fp, priority, depth, state) in enumerate(front):
            _check(fp == CrawlRequest(url).fingerprint and priority == depth == 0)
            _check(state in ("done", "blocked", "failed") if index < k else state == "pending")
        accepted = {
            (fp, url) for fp, url in db.execute(
                "SELECT r.request_fingerprint,r.url FROM responses r JOIN stage_checkpoints c ON c.run_id=r.run_id "
                "AND c.stage='fetch' AND c.idempotency_key=r.request_fingerprint AND c.status='succeeded' "
                "WHERE r.run_id=? AND r.url=r.final_url AND r.status_code=200 AND r.content_type='text/html' LIMIT 97",
                (run,),
            )
        }
        _check(accepted == {(row[1], row[0]) for row in front[:k] if row[4] == "done"})
        for rid, fp, url, payload in db.execute(
            "SELECT record_id,request_fingerprint,source_url,CASE WHEN length(CAST(data_json AS BLOB))<=4096 "
            "THEN data_json END FROM records WHERE run_id=? LIMIT ?", (run, k * 64 + 1),
        ):
            _check((fp, url) in accepted and rid not in ids and payload is not None)
            member = load_unique_json(payload)[field]
            _check(isinstance(member, str) and 0 < len(member) <= 128)
            ids[rid] = (fp, url, member)
    _check(len(ids) == result["records"])
    raw = read_local_input(output / "records.jsonl", 16 << 20)
    table = read_local_input(output / "records.csv", 4 << 20)
    remaining = dict(ids)
    for line in raw.splitlines():
        row = load_unique_json(line)
        _check(row["run_id"] == run and remaining.pop(row["record_id"]) ==
               (row["request_fingerprint"], row["source_url"], row["data"][field]))
    _check(not remaining)
    remaining = dict(ids)
    for row in csv.DictReader(io.StringIO(table.decode("utf-8-sig"), newline="")):
        _check(remaining.pop(row["record_id"])[1:] == (row["source_url"], row[field]))
    _check(not remaining)
    delivered = {item[2] for item in ids.values()}
    weights = manifest["weights"]
    known = delivered.intersection(weights)
    groups = [{"group_slot": i, "covered": len(known.intersection(members)), "size": len(members),
               "floor": manifest["floors"][name]} for i, (name, members) in enumerate(manifest["roster"].items(), 1)]
    return {"distinct_members": len(known), "weight": sum(weights[item] for item in known), "groups": groups,
            "meets_floors": all(g["covered"] >= g["floor"] for g in groups),
            "minimum_fraction": min(g["covered"] / g["size"] for g in groups),
            "outside_roster": len(delivered - known), "verified_pages": len(accepted), "submitted": k,
            "jsonl_sha256": _sha(raw), "csv_sha256": _sha(table)}


def run(job: Path, roster: Path, directory: str, confirm: str | None = None) -> dict:
    _check(re.fullmatch("[A-Za-z0-9_-]{1,48}", directory))
    _check(not re.fullmatch("(?i:con|prn|aux|nul|(?:com|lpt)[1-9])", directory))
    task_bytes = _read(str(job), 1 << 20).encode()
    roster_bytes = _read(str(roster), 128 << 10).encode()
    task = yaml.load(task_bytes.decode(), Loader=_LiteralTask)
    manifest = load_unique_json(roster_bytes)
    order, plan = _selection(task, manifest)
    original = load_config(job, yaml_text=task_bytes.decode())
    root = job.resolve().parent
    target = root / directory
    _require_local(target)
    _check(not target.exists() and target.resolve() == target and target != original.workspace)
    before = _verify_options(original, original.raw, root)
    scope = _sha(_json([str(job.resolve()), str(roster.resolve()), str(target)]))
    seeds = task["source"]["seeds"]
    task["source"]["seeds"] = [seeds[i] for i in order]
    expected = deepcopy(original.raw)
    expected["source"]["seeds"] = task["source"]["seeds"]
    data = _json(task)
    path = target / "task.json"
    derived = load_config(path, yaml_text=data.decode())
    after = _verify_options(derived, expected, target)
    plan.update(task_sha256=_sha(task_bytes), manifest_sha256=_sha(roster_bytes), derived_sha256=_sha(data),
                original_plan=before, derived_plan=after, directory=directory, scope_sha256=scope, effective_options_sha256=_sha(_json(expected)))
    approval = _sha(_json(plan))
    if confirm is None:
        return {"status": "preview", "confirm_sha256": approval, "plan": plan, "observed": None}
    _check(confirm == approval)
    target.mkdir(mode=0o700)
    _new(target / "plan.json", _json(plan))
    _new(path, data)

    def pinned() -> None:
        _require_local(path)
        _check(read_local_input(path, 1 << 20) == data and read_local_input(target / "plan.json", 1 << 20) == _json(plan))
        _check(_read(str(job), 1 << 20).encode() == task_bytes and _read(str(roster), 128 << 10).encode() == roster_bytes)
        _check(_verify_options(load_config(path, yaml_text=data.decode()), expected, target) == after)

    pinned()
    _check(not derived.workspace.exists() and not derived.workspace.is_symlink())
    with redirect_stdout(sys.stderr):
        result = run_task.execute(str(path), "run", strict=True)
    pinned()
    _check(result["plan_hash"] == after)
    status = result["status"]
    report: dict[str, Any] = {"status": status, "run_status": status, "run_id": result["run_id"],
                              "plan_sha256": approval, "observed": None, "egress": None}
    if status in ("succeeded", "partial_success"):
        report["egress"] = _requests(derived, result, plan["budget"])
        actual = _delivery(derived, result, manifest, plan["budget"])
        _check(report["egress"]["audit_response_main"] >= actual["verified_pages"])
        report["observed"] = actual
        report["status"] = ("below_floor" if not actual["meets_floors"] else
                            "verified" if status == "succeeded" and result["exit_code"] == 0 else "incomplete")
    _new(target / "receipt.json", _json(report))
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("task", type=Path)
    parser.add_argument("roster", type=Path)
    parser.add_argument("new_directory")
    parser.add_argument("--confirm", action="append")
    args = parser.parse_args(argv)
    try:
        _check(not args.confirm or len(args.confirm) == 1)
        report = run(args.task, args.roster, args.new_directory, args.confirm[0] if args.confirm else None)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, RuntimeError,
            sqlite3.Error, yaml.YAMLError, csv.Error, OverflowError, OmniCrawlError):
        print(json.dumps({"status": "unverified", "observed": None}), file=sys.stderr)
        return 1
    print(json.dumps(report))
    return 0 if report["status"] in ("preview", "verified") else 1


if __name__ == "__main__":
    raise SystemExit(main())
