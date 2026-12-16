"""Real host startup boundary for a known signed, native local-file template."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.commands.template_market_install import install_template
from omnicrawler.core.config import load_config
from omnicrawler.plugins.market_client import catalog_cache_path, catalog_entry_identity
from omnicrawler.services import verified_template_launch as launch
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.verified_delivery import read_verified_delivery
from omnicrawler.templates.capture import config_digest

HOST = Path(__file__).resolve().parents[3]
ID = "geodata/market/local-geojson"
VERSION = "1.0.1"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _start(db: Path, run_id: str) -> dict:
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        (raw,) = conn.execute(
            "SELECT details_json FROM run_state_events WHERE run_id=? AND from_state='pending' "
            "AND to_state='running' AND reason='start'", (run_id,),
        ).fetchone()
        return json.loads(raw)


def test_verified_launch_uses_live_verification_not_editable_install_or_task_claims(tmp_path, monkeypatch):
    market = Path(os.environ.get("OMNI_TEST_MARKET_ROOT", HOST.parent / "OmniCrawler-market")).resolve()
    if not (market / "catalog.json.sig").is_file():
        pytest.skip("The public signed sibling market is needed for this acceptance")
    catalog = json.loads((market / "catalog.json").read_bytes())
    (entry,) = [row for row in catalog["templates"] if row["id"] == ID and row["version"] == VERSION]
    body = (market / entry["package_manifest_file"]).parent / "sample/body.txt"

    def no_network(*_args, **_kwargs):
        pytest.fail("owned local file acceptance must never connect or resolve a host")

    for owner, method in [(socket, "getaddrinfo"), (socket.socket, "connect"), (socket.socket, "connect_ex")]:
        monkeypatch.setattr(owner, method, no_network)
    monkeypatch.setattr(launch, "application_dir", lambda: HOST)

    def prepare(name):
        project = tmp_path / name
        project.mkdir()
        monkeypatch.chdir(project)
        (project / "source.geojson").write_bytes(body.read_bytes())
        installed = install_template(ID, config_path="", catalog=str(market), version=VERSION)
        return project, Path(installed["installed"]).parent

    def run(project, source="source.geojson"):
        return launch.run_local_verified_template(
            ID, catalog_dir=market, version=VERSION, parameters={"geojson_file": source},
            target=project / "task.yaml",
        )

    root, package = prepare("accepted")
    (package / ".omnicrawler-install.json").unlink()
    cache = catalog_cache_path(root / "templates_installed/.catalog-cache", str(market))
    old_temporary = cache.with_name(cache.name + ".tmp")
    old_temporary.write_bytes(b"pre-existing ordinary marker")
    result = run(root)
    assert old_temporary.read_bytes() == b"pre-existing ordinary marker"
    assert result["status"] == "succeeded"
    config = load_config(root / "task.yaml")
    proof = _start(config.workspace / "state.sqlite3", result["run_id"])["verified_template_launch"]
    assert proof == {
        "format": 1, "kind": "template", "id": ID, "version": VERSION,
        "catalog_content_sha256": _digest(market / "catalog.json"),
        "entry_sha256": catalog_entry_identity(entry),
        "package_manifest_sha256": _digest(package / "package.manifest.json"),
        "template_sha256": _digest(package / "template.yaml"),
        "config_sha256": config_digest(config),
        "rendered_yaml_sha256": _digest(root / "task.yaml"),
    }
    assert read_verified_delivery(config.workspace, result["run_id"]).records_total == 2
    ordinary = ApplicationService(root / "task.yaml").run()
    assert ordinary["run_id"] != result["run_id"]
    assert _start(config.workspace / "state.sqlite3", ordinary["run_id"]) == {}

    own_source = root / "source.geojson"
    root, _ = prepare("outside")
    with pytest.raises(PermissionError, match="配置文件目录"):
        run(root, str(own_source))
    assert not (root / "task.yaml").exists()
    assert not (root / "work").exists()

    root, _ = prepare("edited")
    create = launch._create_once

    def edited(path, payload):
        create(path, payload)
        path.write_bytes(payload + b"\n# saved by a local editor\n")

    monkeypatch.setattr(launch, "_create_once", edited)
    with pytest.raises(ValueError, match="任务文件已改变"):
        run(root)
    assert not (load_config(root / "task.yaml").workspace / "state.sqlite3").exists()
