"""Verify the native two-step announcement flow using local Atom and HTML fixtures."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass, replace
from html import escape
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.extraction.extractors import HTMLProcessor
from omnicrawler.sources.sources import GenericSource
from omnicrawler.state.state_store import StateStore

TASK = Path(__file__).with_name("task.yaml")
BASE = "https://public-office.invalid"
FEED = f"{BASE}/announcements.atom"
ATOM = "http://www.w3.org/2005/Atom"
TASK_ID = "example.public-announcement-changes"
SCOPE = "atom-links-and-html-notices-v1"
DATES = tuple(f"2026-01-{day:02d}T09:00:00Z" for day in range(5, 10))


@dataclass(frozen=True)
class Notice:
    key: str
    title: str
    body: str
    published_at: str
    effective_date: str

    @property
    def url(self) -> str:
        return f"{BASE}/notices/{self.key}"


HOURS = Notice("hours", "Office hours", "The office closes at 17:00.", "2026-01-03", "2026-01-12")
LATER_HOURS = replace(HOURS, body="The office closes at 18:00.", effective_date="2026-01-13")
PARKING = Notice("parking", "Parking permits", "Permits are available at reception.", "2026-01-04", "2026-01-15")
LIBRARY = Notice("library", "Library notice", "The reading room is open.", "2026-01-04", "2026-01-16")
RECYCLING = Notice("recycling", "Recycling day", "Collection is on Friday.", "2026-01-06", "2026-01-16")
BASELINE = (HOURS, PARKING, LIBRARY)
FULL = (LATER_HOURS, PARKING, LIBRARY, RECYCLING)
SNAPSHOTS = (
    ("01-baseline", BASELINE),
    ("02-new-and-modified", FULL),
    ("03-timestamp-only", FULL),
    ("04-partial", (LATER_HOURS, PARKING, RECYCLING)),
    ("05-restored", FULL),
)


def offline_only(event: str, _args: tuple[Any, ...]) -> None:
    if event.startswith("socket."):
        raise RuntimeError(f"Network operation attempted in the offline example: {event}")


def write_fixture(directory: Path, timestamp: str, notices: tuple[Notice, ...]) -> dict[str, Path]:
    """Write test inputs, without reading or interpreting feed or HTML content."""
    directory.mkdir()
    ET.register_namespace("", ATOM)

    def element(parent: ET.Element, name: str, value: str) -> None:
        ET.SubElement(parent, f"{{{ATOM}}}{name}").text = value

    feed = ET.Element(f"{{{ATOM}}}feed")
    element(feed, "id", "urn:example:feed:public-office")
    element(feed, "title", "Public announcements")
    element(feed, "updated", timestamp)
    author = ET.SubElement(feed, f"{{{ATOM}}}author")
    element(author, "name", "Synthetic public office")
    pages = {}
    for notice in notices:
        entry = ET.SubElement(feed, f"{{{ATOM}}}entry")
        element(entry, "id", f"urn:example:notice:{notice.key}")
        element(entry, "title", notice.title)
        element(entry, "updated", timestamp)
        ET.SubElement(entry, f"{{{ATOM}}}link", {"rel": "alternate", "href": notice.url})
        page = directory / f"{notice.key}.html"
        page.write_text(
            '<!doctype html><html lang="en"><meta charset="utf-8"><article class="notice">'
            f'<h1>{escape(notice.title)}</h1><p class="notice-body">{escape(notice.body)}</p>'
            f'<a class="permalink" href="{escape(notice.url)}">Permalink</a>'
            f'<time class="published" datetime="{escape(notice.published_at)}">{escape(notice.published_at)}</time>'
            f'<time class="effective" datetime="{escape(notice.effective_date)}">{escape(notice.effective_date)}</time>'
            "</article></html>",
            encoding="utf-8",
        )
        pages[notice.url] = page
    ET.ElementTree(feed).write(directory / "feed.atom", encoding="utf-8", xml_declaration=True)
    return pages


def fixture_response(request: CrawlRequest, path: Path, kind: str) -> FetchResult:
    return FetchResult(request, request.url, 200, {"content-type": kind}, path.read_bytes(), 0.0)


def records_from_snapshot(
    source: GenericSource, processor: HTMLProcessor, directory: Path, pages: dict[str, Path],
) -> list[ExtractedRecord]:
    seeds = source.seed()
    if [seed.url for seed in seeds] != [FEED]:
        raise ValueError("The offline recipe must use the synthetic feed seed")
    request = seeds[0]
    feed = fixture_response(request, directory / "feed.atom", "application/atom+xml")
    # Atom discovery yields links + feed dates; the detail endpoint provides the actual announcement.
    records = []
    for discovered in source.discover(feed):
        page = fixture_response(discovered, pages[discovered.url], "text/html; charset=utf-8")
        extracted = processor.process(page).records
        if len(extracted) != 1:
            raise ValueError(f"Expected one announcement on {discovered.url}, got {len(extracted)}")
        record = extracted[0]
        if record.data.get("url") != discovered.url:
            raise ValueError(f"The permalink must match the stable feed link: {discovered.url}")
        required = ("title", "body", "published_at", "effective_date")
        if any(not record.data.get(field) for field in required):
            raise ValueError(f"Incomplete detail extraction: {discovered.url}")
        record.data["feed_timestamp"] = discovered.meta.get("sitemap_lastmod")
        record.evidence["feed_url"] = FEED
        records.append(record)
    return records


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def expect_data(notice: Notice, timestamp: str) -> dict[str, str]:
    return {
        "url": notice.url, "title": notice.title, "body": notice.body,
        "published_at": notice.published_at, "effective_date": notice.effective_date,
        "feed_timestamp": timestamp,
    }


def check_observation(snapshot: int, report: dict[str, Any]) -> None:
    retained = BASELINE if snapshot == 0 else FULL
    current = SNAPSHOTS[snapshot][1]
    timestamp = DATES[snapshot]
    require(
        report["observed"] == {n.url: expect_data(n, timestamp) for n in current},
        "Native discovery, date metadata or detail extraction differs from fixture",
    )
    require(
        report["retained"] == {
            n.url: expect_data(n, DATES[2] if snapshot == 3 and n == LIBRARY else timestamp)
            for n in retained
        },
        "Retained entity state differs; absence must not be recorded as deletion",
    )
    expected = Counter()
    if snapshot == 0:
        expected.update(("added", n.url, True) for n in BASELINE)
    elif snapshot == 1:
        expected.update([("added", RECYCLING.url, False), ("modified", HOURS.url, False)])

    changes = report["changes"]
    observed = Counter((c["change_type"], (c["after"] or c["before"])["url"], c["baseline"]) for c in changes)
    require(observed == expected, f"Unexpected native changes: {observed}")
    require(report["queued_deliveries"] == 0, "The sample must not queue notifications")
    if snapshot == 1:
        edit = next(c for c in changes if c["change_type"] == "modified")
        require(set(edit["modified_fields"]) == {"body", "effective_date"}, "Modification field list differs")
        require(edit["before"] == expect_data(HOURS, DATES[0]), "Missing original wording or dates")
        require(edit["after"] == expect_data(LATER_HOURS, timestamp), "Missing amended wording or dates")
        new = next(c for c in changes if c["change_type"] == "added")
        require(new["before"] is None and new["after"] == expect_data(RECYCLING, timestamp), "New evidence differs")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="fresh directory for synthetic inputs, reports and native SQLite state")
    args = parser.parse_args()
    sys.addaudithook(offline_only)

    config = load_config(TASK)
    updates = config.section("updates")
    require(updates["enabled"] is True, "The recipe must configure record updates")
    require(updates["notifications"]["enabled"] is False, "The recipe must keep notifications disabled")
    require(updates["notifications"]["include_removed"] is False, "The feed does not prove withdrawal")
    args.output.mkdir(parents=True, exist_ok=False)
    source, processor = GenericSource(config), HTMLProcessor(config)
    for snapshot, ((name, notices), timestamp) in enumerate(zip(SNAPSHOTS, DATES, strict=True)):
        directory = args.output / name
        pages = write_fixture(directory, timestamp, notices)
        records = records_from_snapshot(source, processor, directory, pages)

        # Reopen the native state per snapshot, so retention does not depend on in-process memory.
        with StateStore(args.output / "state.sqlite3", records_fts_enabled=False) as state:
            run_id = state.start_run(config.section("project")["name"], str(TASK), task_id=TASK_ID)
            state.save_checkpoint(run_id, "setup", "setup", {"comparison_scope": SCOPE})
            changes = state.track_semantic_changes(
                run_id, records, identity_fields=tuple(updates["identity_fields"]),
                ignored_fields=set(updates["ignored_fields"]), notification=None,
            )
            state.finish_run(run_id, "succeeded", {"observed": len(records), "changes": len(changes)})
            retained = {
                row["source_url"]: json.loads(row["data_json"])
                for row in state.rows(
                    "SELECT source_url, data_json FROM entity_observations "
                    "WHERE task_key=? AND comparison_scope=? ORDER BY id",
                    (f"id:{TASK_ID}", SCOPE),
                )
            }
            report = {
                "snapshot": name,
                "run_id": run_id,
                "observed": {r.source_url: r.data for r in records},
                "retained": retained,
                "changes": changes,
                "notification_enabled": updates["notifications"]["enabled"],
                "queued_deliveries": state.rows(
                    "SELECT (SELECT COUNT(*) FROM deliveries) + "
                    "(SELECT COUNT(*) FROM target_deliveries) AS count"
                )[0]["count"],
            }
        (directory / "observed.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        check_observation(snapshot, report)
        meaningful = sum(not c["baseline"] for c in changes)
        print(f"{name}: {len(records)} observed, {len(retained)} retained, {meaningful} meaningful changes")
    print(f"Offline acceptance passed; evidence: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
