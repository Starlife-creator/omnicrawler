"""Compare the public status formats against the same real checkpoint queue."""
from __future__ import annotations

import json
import re
from pathlib import Path

from omnicrawler import cli
from omnicrawler.core.models import CrawlRequest
from omnicrawler.state import StateStore


def _mixed_workspace(root: Path) -> tuple[Path, str]:
    config = root / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "offline", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["sample.json"]},
        "cralw": {},  # a real configuration warning, also visible to text users
    }), encoding="utf-8")
    with StateStore(root / "work" / "state.sqlite3") as state:
        run_id = state.start_run("offline", str(config))
        for n in range(7):
            state.enqueue(CrawlRequest(url=(root / f"input-{n}.json").as_uri()))
        a, b, failed, blocked, _in_progress = state.claim(5)
        state.mark_done(a.fingerprint)
        state.mark_done(b.fingerprint)
        error = OSError("No space left on device")
        state.mark_failed(failed, error, max_attempts=1)
        state.add_error(run_id, failed, "write", error, retryable=False)
        state.mark_done(blocked.fingerprint, status="blocked")
    return config, run_id


def test_status_text_and_json_agree_on_the_workspace_queue(tmp_path: Path, capsys) -> None:
    config, run_id = _mixed_workspace(tmp_path)
    args = ["status", "-c", str(config)]
    cli.main(args)
    machine = json.loads(capsys.readouterr().out)
    frontier = machine["crawl"]["totals"]["frontier"]
    assert frontier == {"done": 2, "failed": 1, "in_progress": 1, "pending": 2, "blocked": 1}

    cli.main([*args, "--format", "text"])
    text = capsys.readouterr().out
    for label, status in (("已完成", "done"), ("失败", "failed"), ("已拦截", "blocked"),
                          ("进行中", "in_progress"), ("待处理", "pending")):
        assert re.search(rf"^\s*{label}:\s*{frontier[status]}$", text, re.MULTILINE)
    assert "4/7 (57%)" in text and "工作区" in text
    assert run_id in text and "cralw" in text and "local_resource" in text
    assert not any(line.startswith("{") for line in text.splitlines())

    # --json retains its schema even when a caller explicitly requests text as well.
    cli.main(["--json", *args, "--format", "text"])
    assert json.loads(capsys.readouterr().out) == machine
