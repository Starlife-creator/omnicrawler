"""Verify selective deadline refetch, cancellation and delivery on a loopback-only feed."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from omnicrawler.review.run_compare import compare_runs
from omnicrawler.runtime.run_control import RunControl
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.document_facade import preview_revisions
from omnicrawler.services.revision_export import export_revision_snapshot
from omnicrawler.state import StateStore

Row = dict[str, str]
HOST = "127.0.0.1"
INDEX = ("procedure_id", "lot_id", "notice_id", "previous_notice", "deadline")
DETAIL = (*INDEX, "text")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def save(path: Path, data: Any) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def key(row: Row) -> tuple[str, str]:
    return row["procedure_id"], row["lot_id"]


def detail(row: Row) -> str:
    # Never interpret a source-supplied field as a URL or file path.
    identity = json.dumps([*key(row), row["notice_id"]])
    return "/lots/" + hashlib.sha256(identity.encode()).hexdigest()


def example() -> tuple[list[Row], list[Row]]:
    before = [
        {"procedure_id": "demo", "lot_id": lot, "notice_id": "v1", "previous_notice": "",
         "deadline": "2030-01-12T14:00", "text": f"{lot} closes on 12 January at 14:00."}
        for lot in ("A", "B", "C")
    ]
    after = [{**row, "notice_id": "v2", "previous_notice": "v1"} for row in reversed(before)]
    after[1].update(deadline="2030-01-19T14:00", text="B closes on 19 January at 14:00.")
    return before, after


def task(root: Path, port: int, paths: list[str], *, index: bool) -> Path:
    root.mkdir(exist_ok=True)
    fields = INDEX if index else DETAIL
    return save(root / "task.json", {
        "project": {"name": root.name, "task_id": "example-" + root.name, "root": str(root), "workspace": "work"},
        "source": {"kind": "rest", "seeds": [f"http://{HOST}:{port}{p}" for p in paths]},
        "crawl": {"allow_domains": [HOST], "same_host": True, "max_pages": 3, "max_depth": 0, "concurrency": 1},
        "http": {"allow_private_network": True, "respect_robots": True, "robots_fail_closed": True,
                 "delay_seconds": 0, "max_redirects": 0, "retries": 0, "auto_browser_fallback": False},
        "egress": {"allowed_domains": [HOST], "allowed_ports": [port], "allowed_schemes": ["http"],
                   "maximum_runtime_seconds": 30, "maximum_requests": 6, "maximum_bytes": 1048576},
        "plugins": {"paths": []}, "storage": {"working_records_enabled": True},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {k: {"path": k} for k in fields}},
        "updates": {"enabled": True, "coverage": "observations", "revisit_completed": index,
                    "identity_fields": ["procedure_id", "lot_id"], "ignored_fields": ["notice_id", "previous_notice"]},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    })


def collect(root: Path, config: Path, stage: str, *, resume: bool = False) -> tuple[str, list[Row]]:
    result = ApplicationService(config).run(resume=resume)
    require(result["status"] == "succeeded" and not result["errors"], f"Collection failed: {stage}")
    for fmt in ("csv", "jsonl"):
        path = Path(result["export"]["files"][fmt])
        (root / f"{stage}.{fmt}").write_bytes(path.read_bytes())
    rows = [json.loads(line)["data"] for line in (root / f"{stage}.jsonl").read_text(encoding="utf-8").splitlines()]
    with (root / f"{stage}.csv").open(encoding="utf-8-sig", newline="") as stream:
        table = list(csv.DictReader(stream))
    require(len(rows) == len(table) == result["records"], "Inconsistent record counts")
    require(all((key(a), a["deadline"]) == (key(b), b["deadline"]) for a, b in zip(rows, table, strict=True)),
            "JSONL and CSV disagree")
    save(root / f"{stage}-receipt.json", {"run_id": result["run_id"], "records": len(rows),
                                         "jsonl_sha256": sha(root / f"{stage}.jsonl")})
    return result["run_id"], rows


def cancel_before_fetch(config: Path) -> dict[str, Any]:
    work = config.parent / "work"
    files = [work / "output" / f"records.{fmt}" for fmt in ("jsonl", "csv")]
    prior = [sha(p) for p in files]

    def stop(event: str, _info: dict[str, Any]) -> None:
        if event == "working_run_started":
            RunControl(work).request_stop()

    result = ApplicationService(config).run(callback=stop)
    require(result["status"] == "cancelled" and result["processed"] == 0, "Expected cancellation before fetch")
    require(result["frontier"].get("pending") == 1 and not result["frontier"].get("in_progress"), "Queue lost")
    require(prior == [sha(p) for p in files], "Cancellation changed a previous delivery")
    return {k: result[k] for k in ("run_id", "status", "processed", "frontier")}


def changes(root: Path, left: str, right: str, name: str) -> list[dict[str, Any]]:
    with StateStore(root / "index/work/state.sqlite3") as state:
        report = compare_runs(state, left, right)
    save(root / name, report)
    result: list[dict[str, Any]] = report["changes"]
    for item in result:
        require(item["confirmed"] and item["change_type"] == "modified"
                and tuple(item["modified_fields"]) == ("deadline",), "Unexpected or unresolved change")
        a, b = item["before"], item["after"]
        require(key(a) == key(b) and b["previous_notice"] == a["notice_id"]
                and b["notice_id"] != a["notice_id"], "Broken predecessor or mismatched lot")
    return result


def deliver(root: Path, original: list[Row], corrected: list[Row]) -> dict[str, Any]:
    def revision(rows: list[Row], source: str) -> dict[str, Any]:
        return {
            "revision": rows[0]["notice_id"], "parent": rows[0]["previous_notice"] or None,
            "evidence": {"source": source, "sha256": sha(root / source)},
            "writes": [{"key": list(key(r)), "values": {"deadline": r["deadline"]},
                        "locators": {"deadline": f"line/{i}/data/deadline"}} for i, r in enumerate(rows, 1)],
        }

    revisions = [revision(original, "baseline.jsonl"), revision(corrected, "resumed.jsonl")]
    bundle = {"schema_version": 1, "base_revision": original[0]["notice_id"], "revisions": revisions}
    materials = save(root / "materials.json", {r["revision"]: r["evidence"]["source"] for r in revisions})
    fixture = save(root / "revisions.json", bundle)
    digest = sha(fixture)
    preview = preview_revisions(bundle)
    save(root / "preview.json", preview)
    require(preview["status"] == "ready_for_review" and len(preview["changes"]) == 1
            and preview["changes"][0]["key"] == list(key(corrected[0])), "Unexpected scope")
    target = root / "snapshot.json"
    receipt = export_revision_snapshot(fixture, materials, digest, target)
    require(sha(target) == receipt["sha256"], "Delivery digest changed")
    snapshot = json.loads(target.read_bytes())
    expected = {key(r): r for r in original + corrected}
    require(len(snapshot["records"]) == len(expected) == 3, "Incomplete snapshot")
    require({tuple(r["key"]) for r in snapshot["records"]} == set(expected), "Wrong lot identities")
    for row in snapshot["records"]:
        wanted = expected[tuple(row["key"])]
        value = row["fields"]["deadline"]
        require((value["value"], value["revision"]) == (wanted["deadline"], wanted["notice_id"]),
                "Unexpected value or source revision")
        require(value["sha256"] == sha(root / value["source"]), "Wrong row evidence")
    return receipt


def run(root: Path, before: list[Row], after: list[Row]) -> None:
    """Serve only non-sensitive local test data. The output directory must be new."""
    root = root.resolve()
    root.mkdir()
    for rows in (before, after):
        require(len(rows) == len({key(r) for r in rows}) == 3, "Expected three distinct lots")
        require(len({(r["procedure_id"], r["notice_id"], r["previous_notice"]) for r in rows}) == 1,
                "Mixed notice identities")
    require(not before[0]["previous_notice"] and after[0]["previous_notice"] == before[0]["notice_id"]
            and after[0]["notice_id"] != before[0]["notice_id"], "Invalid correction pair")
    hits: list[str] = []
    pages = {detail(r): [{k: r[k] for k in DETAIL}] for r in before + after}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            if self.path == "/robots.txt":
                body = b"User-agent: *\nAllow: /index\nAllow: /lots/\nDisallow: /\n"
                mime = "text/plain"
            elif self.path in pages:
                body = json.dumps(pages[self.path]).encode()
                mime = "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            pass

    def update(rows: list[Row]) -> None:
        pages["/index"] = [{k: r[k] for k in INDEX} for r in rows]

    with ThreadingHTTPServer((HOST, 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_port
            update(before)
            notice = task(root / "index", port, ["/index"], index=True)
            first, seeds = collect(root, notice, "initial")
            require(len(seeds) == 3, "Missing baseline index")
            details = task(root / "details", port, [detail(r) for r in seeds], index=False)
            _, old = collect(root, details, "baseline")
            require(len(old) == 3 and {key(r): r for r in old} == {key(r): {k: r[k] for k in DETAIL} for r in before},
                    "Missing or incorrect baseline detail")
            boundary = len(hits)
            require(sorted(p for p in hits if p.startswith("/lots/")) == sorted(detail(r) for r in seeds),
                    "Expected exactly one initial request per lot")
            update(after)
            second, _ = collect(root, notice, "updated")
            diff = changes(root, first, second, "comparison.json")
            require(len(diff) == 1, "Expected exactly one deadline change")
            selected = diff[0]["after"]
            details = task(root / "details", port, [detail(selected)], index=False)
            cancelled = cancel_before_fetch(details)
            require(not any(p.startswith("/lots/") for p in hits[boundary:]), "Fetched before resume")
            _, corrected = collect(root, details, "resumed", resume=True)
            require(len(corrected) == 1 and all(corrected[0][k] == selected[k] for k in INDEX),
                    "Detail differs from preview")
            receipt = deliver(root, old, corrected)
            repeat_boundary = len(hits)
            third, repeated = collect(root, notice, "repeat")
            require(not changes(root, second, third, "repeat-comparison.json") and not repeated, "Repeat changed")
            supplemental = [p for p in hits[boundary:repeat_boundary] if p.startswith("/lots/")]
            repeat_details = [p for p in hits[repeat_boundary:] if p.startswith("/lots/")]
            require(supplemental == [detail(selected)] and not repeat_details, "Unexpected supplemental requests")
            require(hits.count("/index") == 3, "Unexpected index request count")
            require(sha(root / "snapshot.json") == receipt["sha256"], "Repeat changed snapshot")
            report = {"changed_key": key(selected), "cancellation": cancelled, "delivery": receipt,
                      "index_requests": hits.count("/index"), "robots_requests": hits.count("/robots.txt"),
                      "baseline_requests": sum(p.startswith("/lots/") for p in hits[:boundary]),
                      "supplemental_requests": len(supplemental), "repeat_requests": len(repeat_details),
                      "repeat_changes": len(repeated)}
            save(root / "report.json", report)
            print(json.dumps(report, ensure_ascii=False))
        finally:
            server.shutdown()
            thread.join(timeout=5)
            save(root / "requests.json", hits)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New directory for this local demonstration")
    args = parser.parse_args()
    run(args.directory, *example())
