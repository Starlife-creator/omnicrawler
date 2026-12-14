"""Collect an explicit series of public French HTML notices through OmniCrawler."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

from omnicrawler.core.archived_source import read_archived_source
from omnicrawler.pipeline._reprocess_source import latest_source_archives
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.tender_review import review_tenders
from omnicrawler.state import StateStore


def collect(directory: Path, urls: list[str]) -> Path:
    """No autodiscovery or off-site redirects. Stop on any missing or ambiguous response."""
    hosts = set()
    for url in urls:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.port not in (None, 443)
                or parsed.username is not None or parsed.query or parsed.fragment):
            raise ValueError("Use public HTTPS notices without credentials, query strings or fragments")
        hosts.add(parsed.hostname)
    if len(hosts) != 1 or len(set(urls)) != len(urls) or not 2 <= len(urls) <= 8:
        raise ValueError("Choose two to eight distinct notice URLs from a single public site")
    directory = directory.resolve()
    directory.mkdir()
    config = directory / "task.json"
    settings = {
        "project": {"name": "Tender HTML", "root": ".", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": urls},
        "crawl": {"max_depth": 0, "max_pages": len(urls), "same_host": True, "concurrency": 1,
                  "allow_domains": sorted(hosts)},
        "http": {"respect_robots": True, "robots_fail_closed": True, "delay_seconds": 2, "retries": 0,
                 "max_redirects": 0, "auto_browser_fallback": False, "max_response_bytes": 2097152},
        "egress": {"allowed_domains": sorted(hosts), "allowed_schemes": ["https"], "allowed_ports": [443],
                   "maximum_requests": 2 * len(urls) + 1, "maximum_bytes": 16777216, "maximum_runtime_seconds": 120},
        "plugins": {"paths": []}, "ai": {"mode": "disabled"}, "incremental": {"archive_raw": True},
        "extract": {"fields": {"title": {"selector": "title"}}},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }
    config.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    result = ApplicationService(config).run()
    receipt = {k: result.get(k) for k in ("run_id", "status", "responses", "processed", "errors", "frontier")}
    (directory / "collection.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    if result["status"] != "succeeded" or result["errors"]:
        raise ValueError("Incomplete collection. Check collection.json and the run log.")
    return prepare(directory, result["run_id"], urls)


def prepare(directory: Path, run_id: str, urls: list[str]) -> Path:
    """Bind original HTML archives to the requested order; never fetch a missing page."""
    workspace = directory / "work"
    with StateStore(workspace / "state.sqlite3") as state:
        rows = latest_source_archives(state, run_id, limit=len(urls) + 1)
    by_url = {r["url"]: r for r in rows}
    if len(rows) != len(urls) or set(by_url) != set(urls):
        raise ValueError("Expected one response per requested notice")
    items = []
    for url in urls:
        row = by_url[url]
        if (row["status_code"] != 200 or row["final_url"] != url
                or row["content_type"].split(";")[0].lower() != "text/html"):
            raise ValueError("Expected unchanged URLs and HTML responses")
        read_archived_source(workspace / "raw", workspace, row, 2097152,
                             label="HTML", suffixes={".html", ".htm"})
        items.append({"source": url, "file": Path(row["raw_path"]).relative_to(directory).as_posix()})
    recipe = directory / "notices.json"
    with recipe.open("x", encoding="utf-8") as output:
        json.dump({"rule": {"selector": "time.reception-des-offres"}, "notices": items}, output, indent=2)
    return recipe


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New directory for evidence and review")
    parser.add_argument("urls", nargs="+", help="Explicit HTTPS HTML notices, earliest first")
    args = parser.parse_args()
    print(json.dumps(review_tenders(collect(args.directory, args.urls)), ensure_ascii=False, indent=2))
