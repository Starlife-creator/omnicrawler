"""A native receipt preview must not initialize the cold application profile."""
from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import yaml

from tools.child_env import utf8_env


def test_verified_delivery_preview_does_not_initialize_runtime_or_logs(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    source = checkout / "src"
    shutil.copytree(
        Path(__file__).resolve().parents[3] / "src" / "omnicrawler", source / "omnicrawler",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    (checkout / ".runtime").mkdir()
    raw = tmp_path / "owned.json"
    raw.write_text('[{"title":"owner-only-row","qty":29}]', encoding="utf8")
    config = tmp_path / "task.yaml"
    work = tmp_path / "work"
    config.write_text(yaml.safe_dump({
        "project": {"name": "cold-delivery", "task_id": "cold-delivery", "workspace": "work"},
        "source": {"kind": "file", "local_files": [raw.name]},
        "extract": {"mode": "json", "item_path": "$[*]"},
        "crawl": {"max_pages": 1, "concurrency": 1},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
        "egress": {"enabled": False},
        "ai": {"mode": "disabled"},
        "plugins": {"paths": [], "enabled_market_plugins": []},
    }), encoding="utf8")

    def cli(profile: Path, *argv: object, rc: int = 0) -> subprocess.CompletedProcess[str]:
        env = utf8_env({
            "PYTHONPATH": str(source),
            "HOME": str(profile), "USERPROFILE": str(profile), "LOCALAPPDATA": str(profile),
            "APPDATA": str(profile), "OMNICRAWL_INSTALL_ROOT": str(checkout), "OMNICRAWL_AI_PROVIDER": "disabled",
        })
        result = subprocess.run(
            [sys.executable, "-B", "-m", "omnicrawler", *map(str, argv)],
            cwd=tmp_path, env=env, capture_output=True, encoding="utf8", timeout=45,
        )
        assert result.returncode == rc, (result.stdout, result.stderr)
        return result

    normal = tmp_path / "writer-profile"
    cli(normal, "run", "-c", config, "--json")
    assert (normal / "OmniCrawler" / ".omnicrawler" / "cache").is_dir()
    assert (normal / "OmniCrawler" / "logs" / "omnicrawler.log").is_file()
    with closing(sqlite3.connect((work / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as conn:
        run, = conn.execute("SELECT run_id FROM runs WHERE status='succeeded'").fetchone()

    def snapshot() -> dict[str, tuple[bytes, int]]:
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                for p in (work / "output").iterdir() if p.is_file()}

    before = snapshot()
    assert {"summary.json", "pipeline_summary.json", "records.csv", "records.jsonl"} <= before.keys()
    cold = tmp_path / "never-created-profile"
    for fmt in ("jsonl", "csv"):
        result = cli(cold, "delivery", "read-verified", "--run-id", run, "--workspace", work,
                     "--format", fmt, "--limit", 1, "--json")
        value = json.loads(result.stdout)
        assert value["run_id"] == run and value["format"] == fmt and value["records_total"] == 1
        assert value["placement"] == "published" and value["files_verified"] >= 4
        assert "owner-only-row" in result.stdout and str(cold) not in result.stderr
        assert not cold.exists()

    # Missing/unknown is still a clear refusal, not a loose or empty preview.
    failure = cli(cold, "--log-level", "DEBUG", "delivery", "read-verified", "--workspace", work,
                  "--run-id", "other-valid-looking-run", rc=1)
    assert "无法核验指定运行" in failure.stderr
    assert "Traceback" not in failure.stderr and str(tmp_path) not in failure.stderr
    assert not failure.stdout and not cold.exists()
    assert snapshot() == before

    creator = tmp_path / "creator-profile"
    new_delivery = tmp_path / "one-selected-field.zip"
    cli(creator, "delivery", "create", "--config", config, "--run-id", run, "--field", "title",
        "--output", new_delivery, "--json")
    assert new_delivery.is_file()
    assert (creator / "OmniCrawler" / ".omnicrawler" / "cache").is_dir()
    assert (creator / "OmniCrawler" / "logs" / "omnicrawler.log").is_file()
    assert snapshot() == before
