from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.verified_delivery import pending_delivery_custody


def test_public_switch_before_commit_is_pending_custody(tmp_path: Path) -> None:
    task = tmp_path / "task.json"
    source = tmp_path / "input.json"
    def write(data: object) -> None:
        source.write_text(json.dumps(data), encoding="utf-8")
    write({"items": [{"id": "fixture-001", "amount": "29", "label": "amended"},
                      {"id": "fixture-002", "amount": "17.5", "label": "unchanged"}]})
    task.write_text(json.dumps({
        "project": {"name": "custody-fallback", "task_id": "custody-fallback", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "extract": {"mode": "json", "item_path": "$.items[*]",
                    "fields": {"id": "$.id", "amount": "$.amount", "label": "$.label"},
                    "deduplicate_by": ["id"]},
        "incremental": {"skip_unchanged": False},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False, "verify_jsonl": True,
                    "verify_records_csv": True, "retain_verified_previous": True},
        "egress": {"enabled": False}, "ai": {"mode": "disabled"},
        "updates": {"enabled": False, "notifications": {"enabled": False}},
        "plugins": {"paths": [], "enabled_market_plugins": []},
    }), encoding="utf-8")
    a = ApplicationService(task).run()
    assert a["status"] == "succeeded"
    write({"items": [{"id": "fixture-001", "amount": "31", "label": "amended"},
                      {"id": "fixture-002", "amount": "17.5", "label": "unchanged"}]})
    src = Path(__file__).resolve().parents[3] / "src"
    child = ("import os,sys\n"
             "from omnicrawler.core.config import load_config\n"
             "from omnicrawler.pipeline import Pipeline\n"
             "with Pipeline(load_config(sys.argv[1])) as pipe:\n"
             "    def crash(*a, **k): os._exit(78)\n"
             "    pipe.state.finish_export = crash\n"
             "    pipe.run(run_pdf=False)\n")
    env = {**os.environ, "PYTHONPATH": str(src) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    proc = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", child, str(task)],
                          capture_output=True, text=True, encoding="utf-8", env=env,
                          cwd=tmp_path, timeout=60)
    assert proc.returncode == 78, (proc.returncode, proc.stderr[-1000:])
    pending = pending_delivery_custody(load_config(task))
    assert pending is not None
    assert pending.previous_run_id == a["run_id"]
    assert pending.run_id != a["run_id"]
    alt = tmp_path / "task-alt.json"
    alt.write_bytes(task.read_bytes())
    alt_pending = pending_delivery_custody(load_config(alt))
    assert alt_pending is not None
    assert alt_pending.previous_run_id == a["run_id"]
    assert alt_pending.run_id == pending.run_id


@pytest.mark.parametrize("crash_target", ["finish_export", "finish_run"])
def test_noop_succeeded_predecessor_is_skipped_for_custody(tmp_path: Path, crash_target: str) -> None:
    task = tmp_path / "task.json"
    source = tmp_path / "input.json"
    def write(amount: str) -> None:
        source.write_text(json.dumps({"items": [{"id": "fixture-001", "amount": amount, "label": "amended"},
                                                {"id": "fixture-002", "amount": "17.5", "label": "unchanged"}]}), encoding="utf-8")
    write("29")
    task.write_text(json.dumps({
        "project": {"name": "custody-noop", "task_id": "custody-noop", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "extract": {"mode": "json", "item_path": "$.items[*]",
                    "fields": {"id": "$.id", "amount": "$.amount", "label": "$.label"}, "deduplicate_by": ["id"]},
        "incremental": {"skip_unchanged": False},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False, "verify_jsonl": True,
                    "verify_records_csv": True, "retain_verified_previous": True},
        "egress": {"enabled": False}, "ai": {"mode": "disabled"},
        "updates": {"enabled": False, "notifications": {"enabled": False}},
        "plugins": {"paths": [], "enabled_market_plugins": []},
    }), encoding="utf-8")
    a = ApplicationService(task).run()
    assert a["status"] == "succeeded"
    noop = ApplicationService(task).run()
    assert noop["status"] == "succeeded"
    assert noop["export"]["delivery_outcome"]["reason"] == "no_business_change"
    write("31")
    src = Path(__file__).resolve().parents[3] / "src"
    child = ("import os,sys\n"
             "from omnicrawler.core.config import load_config\n"
             "from omnicrawler.pipeline import Pipeline\n"
             "with Pipeline(load_config(sys.argv[1])) as pipe:\n"
             "    def crash(*a, **k): os._exit(78)\n"
             f"    pipe.state.{crash_target} = crash\n"
             "    pipe.run(run_pdf=False)\n")
    env = {**os.environ, "PYTHONPATH": str(src) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    proc = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", child, str(task)],
                          capture_output=True, text=True, encoding="utf-8", env=env, cwd=tmp_path, timeout=60)
    assert proc.returncode == 78, (proc.returncode, proc.stderr[-1000:])
    pending = pending_delivery_custody(load_config(task))
    assert pending is not None
    assert pending.previous_run_id == a["run_id"]
    assert pending.run_id not in {a["run_id"], noop["run_id"]}
