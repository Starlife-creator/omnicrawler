"""A relocated local workspace must resume its queue rather than replay old input."""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest
import yaml

from omnicrawler.commands.workspace import execute
from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.sources.local_files import seed
from omnicrawler.state import StateStore


def _project(tmp_path: Path) -> tuple[Path, Path]:
    original = tmp_path / "original"
    inputs = original / "work" / "inputs"
    inputs.mkdir(parents=True)
    files = ["first.html", "第二项 #2.html"]
    for index, name in enumerate(files):
        (inputs / name).write_text(f"<h1>fixture {index}</h1>", encoding="utf-8")
    config = original / "task.yaml"
    raw = {
        "project": {"name": "relocate", "task_id": "portable-id", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_root": "work/inputs", "local_files": files},
        "crawl": {"concurrency": 1, "max_depth": 0, "max_pages": 5},
        "extract": {"mode": "html", "fields": {"title": {"selector": "h1"}}},
        "outputs": {"jsonl": False, "csv": False, "xlsx": False},
    }
    config.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return config, original / "work" / "state.sqlite3"


@pytest.mark.parametrize("claimed", [False, True], ids=["pending", "in-progress"])
def test_resume_imported_local_queue_exactly_once_without_original(tmp_path, claimed):
    config, database = _project(tmp_path)
    first = ApplicationService(config).run(max_pages=1)
    assert first["processed"] == 1
    with StateStore(database) as state:
        rows = state.rows("SELECT url,status FROM frontier ORDER BY id")
        assert [row["status"] for row in rows] == ["done", "pending"]
        if claimed:
            assert state.claim(1)[0].url == rows[1]["url"]
        first_run = first["run_id"]
        history = state.rows("SELECT request_fingerprint,source_url,data_json FROM records WHERE run_id=?", (first_run,))
        assert history
    package = tmp_path / "input.zip"
    execute(str(config), "package", target=str(package))
    # The import and resume must not depend on anything at the old location.
    config.parent.rename(tmp_path / "original-offline")
    destination = tmp_path / "迁移后"
    result = execute("", "import", target=str(package), destination=str(destination))
    assert not result["review_required"]
    restored = load_config(destination / "config.yaml")
    completed, pending = seed(restored)
    resumed = ApplicationService(restored.path).run(resume=True)
    assert resumed["processed"] == 1
    assert resumed["status"] == "succeeded"

    with StateStore(restored.workspace / "state.sqlite3") as state:
        assert state.rows("SELECT request_fingerprint,source_url,data_json FROM records WHERE run_id=?", (first_run,)) == history
        rows = state.rows("SELECT id,url,fingerprint,status,meta_json FROM frontier ORDER BY id")
        assert [(r["url"], r["fingerprint"], r["status"]) for r in rows] == [
            (item.url, item.fingerprint, "done") for item in (completed, pending)
        ]
        assert json.loads(rows[1]["meta_json"])["root_url"] == pending.url
        observed = state.rows("SELECT final_url,content_sha256 FROM responses WHERE run_id=?", (resumed["run_id"],))
        assert [(r["final_url"], r["content_sha256"]) for r in observed] == [
            (pending.url, hashlib.sha256(b"<h1>fixture 1</h1>").hexdigest())
        ]
    assert ApplicationService(restored.path).run(resume=True)["processed"] == 0


@pytest.mark.parametrize("reason", ["not-declared", "not-selected", "missing-file", "unknown-request"])
def test_uncertain_local_queue_refuses_import_without_publishing(tmp_path, reason):
    config, database = _project(tmp_path)
    first, pending = seed(load_config(config))
    with StateStore(database) as state:
        state.enqueue(pending if reason != "unknown-request" else CrawlRequest(pending.url))
    if reason == "missing-file":
        (database.parent / "inputs" / "第二项 #2.html").rename(database.parent / "not-the-same-input.html")
    elif reason in {"not-declared", "not-selected"}:
        raw = yaml.safe_load(config.read_text(encoding="utf-8"))
        if reason == "not-declared":
            raw["source"]["local_files"] = ["first.html"]
        else:
            raw["source"]["seeds"] = [first.url]
        config.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    package = tmp_path / "backup.zip"
    execute(str(config), "package", target=str(package))
    original = package.read_bytes()
    destination = tmp_path / "not-published"
    with pytest.raises(ValueError, match="无法安全迁移本地请求"):
        execute("", "import", target=str(package), destination=str(destination))
    assert not destination.exists()
    assert package.read_bytes() == original
    with StateStore(database) as state:
        assert state.rows("SELECT url,status FROM frontier") == [{"url": pending.url, "status": "pending"}]


@pytest.mark.parametrize("origin", [PureWindowsPath("D:/Archive/task"), PurePosixPath("/archive/task")])
def test_foreign_package_uses_its_own_path_rules_for_local_queue(tmp_path, origin):
    # Produce ordinary payload bytes here; the URI and the package's three
    # origin fields are the ones that a writer on the other OS would persist.
    config, database = _project(tmp_path)
    url = (origin / "work/inputs/first.html").as_uri()
    raw = yaml.safe_load(config.read_text(encoding="utf-8"))
    raw["source"].update(seeds=[url], local_files=["FIRST.HTML" if isinstance(origin, PureWindowsPath) else "first.html"])
    config.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with StateStore(database) as state:
        state.enqueue(CrawlRequest(url, meta={"root_url": url, "source_kind": "file", "local_import": True}))
    package = tmp_path / "local.zip"
    execute(str(config), "package", target=str(package))
    foreign = tmp_path / "foreign.zip"
    with zipfile.ZipFile(package) as old, zipfile.ZipFile(foreign, "w") as new:
        for name in old.namelist():
            payload = old.read(name)
            if name == "omnicrawler-package.json":
                manifest = json.loads(payload)
                manifest.update(workspace_origin=str(origin / "work"), config_origin=str(origin / "task.yaml"),
                                project_root_origin=str(origin))
                payload = json.dumps(manifest).encode()
            new.writestr(name, payload)
    destination = tmp_path / "foreign-restored"
    report = execute("", "import", target=str(foreign), destination=str(destination))
    assert not report["review_required"]
    restored = load_config(destination / "config.yaml")
    assert seed(restored)[0].url == (restored.workspace / "inputs/first.html").as_uri()
    assert ApplicationService(restored.path).run(resume=True)["processed"] == 1
