"""Select a single declared BOAMP correction against a closed, verified first run.

No crawling from links, no freshness assertion, no change to existing deliveries.
Only --collect-one can start a run. Use a private directory with no other writers.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path
from typing import Any

from omnicrawler.core.archived_source import read_archived_source
from omnicrawler.core.config import AppConfig, load_config
from omnicrawler.core.models import CrawlRequest
from omnicrawler.extraction.dila_eforms import parse_dila_notice
from omnicrawler.security.paths import require_workspace_path
from omnicrawler.services.column_preview import _column_snapshot
from omnicrawler.services.delivery_views import load_unique_json
from omnicrawler.services.revision_materials import _require_local, read_local_input

HOST = "echanges.dila.gouv.fr"
ROBOTS = f"https://{HOST}/robots.txt"
LIMIT = 2 * 1024 * 1024
_ARCHIVE = re.compile(
    r"https://echanges\.dila\.gouv\.fr/OPENDATA/BOAMP/(FluxHistorique/Boamp_v240/)?"
    r"([0-9]{4}/[0-9]{2}/[0-9]{2})/([0-9]{2}-[0-9]{1,8})\.xml"
)
_UUID = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
_SHA = r"[a-f0-9]{64}"


def _need(condition: Any) -> None:
    if not condition:
        raise ValueError("清单、运行凭据或归档未通过核验，不能按已取得或可补采处理")


def _fields(row: Any, keys: str) -> None:
    _need(isinstance(row, dict) and set(row) == set(keys.split()))


def _manifest(path: Path, digest: str) -> dict:
    raw = read_local_input(path, 16 * 1024)
    _need(hashlib.sha256(raw).hexdigest() == digest)
    task = load_unique_json(raw)
    _fields(task, "version procedure notices")
    _need(type(task["version"]) is int and task["version"] == 1 and re.fullmatch(_UUID, task["procedure"]))
    entries = task["notices"]
    _need(isinstance(entries, list) and len(entries) == 2)
    dates = []
    for i, row in enumerate(entries):
        confirmed = not i or isinstance(row, dict) and "receipt" in row
        _fields(row, "idweb revision source receipt" if confirmed else "idweb revision source")
        match = _ARCHIVE.fullmatch(row["source"])
        if not match or row["idweb"] != match[3]:
            raise ValueError("只允许清单明确列出的受支持归档及对应编号")
        _need(re.fullmatch(_UUID + "-[0-9]{2}", row["revision"]))
        dates.append((match[1], date.fromisoformat(match[2].replace("/", "-"))))
        if confirmed:
            receipt = row["receipt"]
            _fields(receipt, "workspace run_id sha256")
            _need(re.fullmatch(_SHA, receipt["sha256"]) and re.fullmatch("[a-f0-9]{32}", receipt["run_id"]))
            _need(re.fullmatch(r"[A-Za-z0-9_-]{1,64}(?:/[A-Za-z0-9_-]{1,64}){0,5}", receipt["workspace"]))
    old, new = entries
    _need(old["idweb"] != new["idweb"] and old["revision"] != new["revision"])
    _need(dates[0][0] == dates[1][0] and dates[0][1] <= dates[1][1])
    if "receipt" in new:
        _need(old["receipt"]["run_id"] != new["receipt"]["run_id"])
    return task


def _verify(root: Path, item: dict, procedure: str, previous: dict | None, *, fresh: bool = False) -> dict:
    receipt = item["receipt"]
    _require_local(root / receipt["workspace"])
    work = require_workspace_path(receipt["workspace"], root=root)
    config = AppConfig(path=root / "manifest.json", root=root, raw={}, workspace=work)
    run = receipt["run_id"]
    url = item["source"]
    fp = CrawlRequest(url).fingerprint
    # No StateStore initialization, recency lookup, collapsing repeated rows or fallback to another run.
    with _column_snapshot(config) as db:
        status = db.execute(
            "SELECT status,finished_at,summary_json FROM runs WHERE run_id=? AND length(CAST(summary_json AS BLOB))<=262144",
            (run,),
        ).fetchone()
        _need(status and status[0] == "succeeded" and status[1])
        summary = load_unique_json(status[2])
        _need(summary["run_id"] == run and summary["status"] == "succeeded")
        _need(all(type(summary[k]) is int for k in ("responses", "processed", "errors")))
        _need(summary["responses"] == summary["processed"] == 1 and summary["errors"] == 0)
        rows = db.execute(
            "SELECT request_fingerprint,url,final_url,status_code,content_type,content_sha256,raw_path,size_bytes "
            "FROM responses WHERE run_id=? LIMIT 2", (run,),
        ).fetchall()
        _need(len(rows) == 1)
        row = dict(rows[0])
        _need(row["url"] == row["final_url"] == url and row["status_code"] == 200 and row["request_fingerprint"] == fp)
        _need(row["content_type"] in ("text/xml", "application/xml") and 0 < row["size_bytes"] <= LIMIT)
        if not fresh:
            _need(row["content_sha256"] == receipt["sha256"])
        checkpoint = db.execute(
            "SELECT status,CASE WHEN typeof(payload_json)='text' AND length(CAST(payload_json AS BLOB)) "
            "BETWEEN 1 AND 2048 THEN payload_json END FROM stage_checkpoints "
            "WHERE run_id=? AND stage='fetch' AND idempotency_key=?",
            (run, fp),
        ).fetchone()
        if checkpoint is None:
            raise ValueError("缺少 fetch 检查点")
        if checkpoint[1] is None:
            raise ValueError("fetch 检查点格式无效或超过 2048 字节")
        _need(checkpoint[0] == "succeeded")
        evidence = load_unique_json(checkpoint[1])
        _need(evidence == {"url": url, "status": 200} and type(evidence["status"]) is int)
        archived, _ = read_archived_source(work / "raw", work, row, LIMIT, label="XML", suffixes={".xml"})
    notice = parse_dila_notice(archived.body, "time.reception-des-offres", url)
    _need(notice["idweb"] == item["idweb"] and notice["revision"] == item["revision"]
          and notice["procedure"] == procedure)
    _need(notice.get("parent") == (previous["revision"] if previous else None)
          and notice.get("parent_idweb") == (previous["idweb"] if previous else None))
    return {"source": url, "file": Path(row["raw_path"]).relative_to(root).as_posix(),
            "receipt": {**receipt, "sha256": row["content_sha256"]}}


def settings(url: str) -> dict:
    from omnicrawler.core.utils import user_agent

    return {
        "project": {"name": "Declared tender notice", "root": ".", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": [url]},
        "crawl": {"allow_domains": [HOST], "max_depth": 0, "concurrency": 1, "same_host": True,
                  "max_pages": 1, "max_requests": 1},
        "http": {"engine": "urllib", "user_agent": user_agent(profile="polite_bot"), "respect_robots": True,
                 "robots_fail_closed": True, "verify_tls": True, "resolve_dns": True, "dns_fail_closed": True,
                 "delay_seconds": 2, "retries": 0, "max_redirects": 0, "auto_browser_fallback": False,
                 "max_response_bytes": LIMIT},
        "egress": {"enabled": True, "allowed_domains": [HOST], "allowed_schemes": ["https"],
                   "allowed_ports": [443], "maximum_requests": 2, "maximum_bytes": 2 * LIMIT,
                   "maximum_runtime_seconds": 120},
        "plugins": {"paths": [], "enabled_market_plugins": []}, "ai": {"mode": "disabled"},
        "incremental": {"archive_raw": True, "skip_unchanged": False},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }


def _collect(root: Path, item: dict) -> tuple[dict, dict]:
    from omnicrawler.services.application_service import ApplicationService

    target = root / ("notice-" + item["idweb"])
    target.mkdir(mode=0o700)  # A stale approval cannot overwrite/retry a completed or interrupted attempt.
    task = target / "task.json"
    data = json.dumps(settings(item["source"])).encode()
    with task.open("xb") as handle:
        handle.write(data)
    config = load_config(task, yaml_text=data.decode())
    _need(config.root == target and config.workspace == target / "work" and config.section("source")["seeds"] == [item["source"]])
    result = ApplicationService(task).run()
    _need(read_local_input(task, 16 * 1024) == data and result["status"] == "succeeded" and not result["errors"])
    _need(result["responses"] == result["processed"] == 1 and result["frontier"] == {"done": 1})
    audit = result["egress_audit"]
    _need(audit["enabled"] and audit["write_failures"] == 0)
    log = target / "work/logs/egress-audit.jsonl"
    _need(Path(audit["path"]) == log and not log.with_suffix(".jsonl.1").exists())
    events = [load_unique_json(line) for line in read_local_input(log, 256 * 1024).splitlines()]
    allowed = [(e["purpose"], e["url"]) for e in events if e["event"] == "authorized"]
    replies = [e["url"] for e in events if e["event"] == "response"]
    _need(allowed == [("robots", ROBOTS), ("fetch", item["source"])] and replies == [u for _, u in allowed])
    _need(not any(e["event"] == "blocked" or e.get("credential_headers") for e in events))
    counts = {"main_including_redirects": sum(u != ROBOTS for u in replies),
              "robots": replies.count(ROBOTS), "total": len(replies)}
    return {"workspace": target.name + "/work", "run_id": result["run_id"]}, counts


def select(path: Path, digest: str, *, collect_one: bool = False) -> dict:
    task = _manifest(path, digest)
    root = path.parent.resolve()
    old, new = task["notices"]
    verified = [_verify(root, old, task["procedure"], None)]
    counts = {"main_including_redirects": 0, "robots": 0, "total": 0}
    report: dict[str, Any] = {
        "manifest_sha256": digest, "freshness_checked": False, "source_identity_authenticated": False,
        "runtime_started": False, "requests": counts, "verified_before": 1, "selected": [],
    }
    if "receipt" in new:
        verified.append(_verify(root, new, task["procedure"], old))
        report.update(status="complete_for_manifest", verified_before=2)
    else:
        report.update(status="would_collect_one", selected=[new["idweb"]])
        if not collect_one:
            return report
        _need(_manifest(path, digest) == task)
        receipt, counts = _collect(root, new)
        verified.append(_verify(root, {**new, "receipt": receipt}, task["procedure"], old, fresh=True))
        _need(_verify(root, old, task["procedure"], None) == verified[0])
        report.update(status="collected_one", runtime_started=True, requests=counts,
                      new_receipt=verified[-1]["receipt"])
    _need(_manifest(path, digest) == task)
    report["review_input"] = {"rule": {"selector": "time.reception-des-offres"},
                              "notices": [{"file": v["file"], "source": v["source"]} for v in verified]}
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--manifest-sha256", action="append", required=True)
    parser.add_argument("--collect-one", action="store_true", help="只采显式批准的第二件；缺省仅核验")
    args = parser.parse_args(argv)
    try:
        _need(len(args.manifest_sha256) == 1)
        report = select(args.manifest, args.manifest_sha256[0], collect_one=args.collect_one)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, sqlite3.Error, RuntimeError):
        print(json.dumps({"status": "not_verified", "requests": None}), file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
