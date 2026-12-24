"""Explicitly opted-in shared anonymous GET reuse across separate workspaces."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.runtime.run_control import RunControl
from omnicrawler.services.application_service import ApplicationService


class _Site(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.server.hits.append((self.path, self.headers.get("Accept-Language", "")))  # type: ignore[attr-defined]
        delay = getattr(self.server, "delay", 0.0)
        if delay:
            time.sleep(delay)
        body = json.dumps({
            "id": self.path,
            "value": self.headers.get("Authorization") or self.headers.get("Accept-Language", "plain"),
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):  # noqa: N802
        return


@pytest.fixture
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    server.hits = []  # type: ignore[attr-defined]
    server.delay = 0.0  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _task(tmp_path: Path, site, name: str, count: int = 4, *, shared: Path | None,
          language: str | None = None, ttl: float = 60.0, max_pages: int | None = None,
          source_auth: str | None = None):
    folder = tmp_path / name
    folder.mkdir(parents=True, exist_ok=True)
    headers = {"Accept-Language": language} if language else {}
    source: dict[str, Any] = {"kind": "rest", "seeds": [
        f"http://127.0.0.1:{site.server_port}/item/{index}" for index in range(count)]}
    if source_auth is not None:
        source["headers"] = {"Authorization": source_auth}
    config: dict[str, Any] = {
        "config_version": 2,
        "project": {"name": name, "workspace": "work", "root": "."},
        "source": source,
        "crawl": {"max_depth": 0, "max_pages": max_pages or count + 1, "concurrency": 1},
        "http": {"allow_private_network": True, "respect_robots": False,
                 "retries": 0, "delay_seconds": 0, "headers": headers},
        "egress": {"enabled": True, "allowed_domains": ["127.0.0.1"],
                   "allowed_schemes": ["http"], "allowed_ports": [site.server_port]},
        "extract": {"mode": "json", "item_path": "$",
                    "fields": {"id": {"path": "id"}, "value": {"path": "value"}}},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }
    if source_auth is not None:
        config["egress"]["credential_domains"] = ["127.0.0.1"]
    if shared is not None:
        config["shared_fetch"] = {"enabled": True, "dir": str(shared), "ttl_seconds": ttl}
    path = folder / "task.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _values(task: Path):
    rows = [json.loads(line)["data"] for line in
            (task.parent / "work" / "output" / "records.jsonl").read_text(encoding="utf-8").splitlines()]
    return sorted((row["id"], row["value"]) for row in rows)


def test_second_workspace_reuses_shared_get_without_merging_state(tmp_path: Path, site) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    first = _task(tmp_path, site, "first", shared=shared)
    second = _task(tmp_path, site, "second", shared=shared)
    r1 = ApplicationService(first).run()
    assert r1["status"] == "succeeded" and r1["records"] == 4
    assert len(site.hits) == 4
    r2 = ApplicationService(second).run()
    assert r2["status"] == "succeeded" and r2["records"] == 4
    assert len(site.hits) == 4
    assert _values(first) == _values(second)
    assert "shared_fetch_hit" in (second.parent / "work" / "logs" / "egress-audit.jsonl").read_text(encoding="utf-8")
    assert "shared_fetch_hit" not in (first.parent / "work" / "logs" / "egress-audit.jsonl").read_text(encoding="utf-8")


def test_language_representation_never_crosses_cache_keys(tmp_path: Path, site) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    en = _task(tmp_path, site, "en", shared=shared, language="en-US")
    zh = _task(tmp_path, site, "zh", shared=shared, language="zh-CN")
    assert ApplicationService(en).run()["status"] == "succeeded"
    assert ApplicationService(zh).run()["status"] == "succeeded"
    assert len(site.hits) == 8
    assert {value for _, value in _values(en)} == {"en-US"}
    assert {value for _, value in _values(zh)} == {"zh-CN"}


def test_source_headers_identity_never_shares_redacted_credentials(tmp_path: Path, site) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    alpha = _task(tmp_path, site, "alpha", count=3, shared=shared, source_auth="Bearer alpha")
    beta = _task(tmp_path, site, "beta", count=3, shared=shared, source_auth="Bearer beta")
    assert ApplicationService(alpha).run()["status"] == "succeeded"
    assert ApplicationService(beta).run()["status"] == "succeeded"
    assert len(site.hits) == 6
    assert {value for _, value in _values(alpha)} == {"Bearer alpha"}
    assert {value for _, value in _values(beta)} == {"Bearer beta"}

def test_stricter_subscriber_ttl_forces_a_new_fetch(tmp_path: Path, site) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    first = _task(tmp_path, site, "first", count=2, shared=shared, ttl=60)
    assert ApplicationService(first).run()["status"] == "succeeded"
    assert len(site.hits) == 2
    time.sleep(0.05)
    strict = _task(tmp_path, site, "strict", count=2, shared=shared, ttl=0)
    assert ApplicationService(strict).run()["status"] == "succeeded"
    assert len(site.hits) == 4


def test_cancelling_a_waiter_does_not_cancel_the_holder_fetch(tmp_path: Path, site) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    site.delay = 0.8
    first = _task(tmp_path, site, "holder", count=1, shared=shared)
    waiter = _task(tmp_path, site, "waiter", count=1, shared=shared)
    out: dict[str, dict] = {}

    def run(name: str, task: Path) -> None:
        out[name] = ApplicationService(task).run()

    holder_thread = threading.Thread(target=run, args=("holder", first))
    holder_thread.start()
    deadline = time.monotonic() + 5
    while not site.hits and time.monotonic() < deadline:
        time.sleep(0.01)
    assert site.hits, "holder never started its request"
    waiter_thread = threading.Thread(target=run, args=("waiter", waiter))
    waiter_thread.start()
    time.sleep(0.15)
    RunControl(waiter.parent / "work").request_stop()
    waiter_thread.join(timeout=10)
    holder_thread.join(timeout=10)
    assert not waiter_thread.is_alive() and not holder_thread.is_alive()
    assert out["waiter"]["status"] == "cancelled"
    assert out["holder"]["status"] == "succeeded" and out["holder"]["records"] == 1
    assert len(site.hits) == 1


def test_shared_fetch_opt_in_is_absent_by_default(tmp_path: Path, site) -> None:
    config = _task(tmp_path, site, "plain", count=1, shared=None)
    ApplicationService(config).run()
    assert len(site.hits) == 1


def test_concurrent_tasks_single_flight_each_physical_get(tmp_path: Path, site) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    site.delay = 0.05
    tasks = [_task(tmp_path, site, f"t{index}", count=3, shared=shared) for index in range(2)]
    results: list[dict] = []

    def run(path: Path) -> None:
        results.append(ApplicationService(path).run())

    threads = [threading.Thread(target=run, args=(path,)) for path in tasks]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert all(result.get("status") == "succeeded" and result.get("records") == 3 for result in results)
    assert len(site.hits) == 3
    assert _values(tasks[0]) == _values(tasks[1])
