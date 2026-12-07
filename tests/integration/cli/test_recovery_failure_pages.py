"""Follow the public recovery CLI through a real, strictly local failure queue."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler import cli
from omnicrawler.core.models import CrawlRequest
from omnicrawler.state import StateStore


def _task(root: Path) -> Path:
    config = root / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "offline failures", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["sample.json"]},
    }), encoding="utf-8")
    return config


def _page(config: Path, capsys, *args: str) -> dict:
    cli.main(["--json", "recovery", "failures", "-c", str(config), *args])
    return json.loads(capsys.readouterr().out)


def test_follow_failure_pages_past_the_per_request_cap(tmp_path: Path, capsys) -> None:
    config = _task(tmp_path)
    database = tmp_path / "work" / "state.sqlite3"
    expected = []
    with StateStore(database) as state:
        for n in range(1005):
            req = CrawlRequest((tmp_path / f"input-{n}.json").as_uri())
            state.enqueue(req)
            if n not in {0, 1001}:
                expected.append(req.fingerprint)
        with state.conn:
            state.conn.executemany("UPDATE frontier SET status='failed', attempts=1 WHERE fingerprint=?",
                                   ((fingerprint,) for fingerprint in expected))
    first = _page(config, capsys, "--limit", "1000")
    assert first["total"] == 1003 and first["truncated"]
    assert len(first["failures"]) == 1000
    second = _page(config, capsys, "--limit", "1000", "--offset", str(first["next_offset"]))
    assert second["offset"] == 1000 and second["total"] == first["total"]
    assert not second["truncated"] and second["next_offset"] is None
    assert [row["fingerprint"] for row in [*first["failures"], *second["failures"]]] == expected
    beyond = _page(config, capsys, "--limit", "1000", "--offset", str(2**63))
    assert beyond["failures"] == [] and beyond["total"] == 1003
    assert not beyond["truncated"] and beyond["next_offset"] is None
    with StateStore(database) as state:
        assert state.conn.execute("SELECT COUNT(*) FROM frontier WHERE status='failed' AND attempts=1").fetchone()[0] == 1003
        assert state.conn.execute("SELECT COUNT(*) FROM frontier WHERE status='pending' AND attempts=0").fetchone()[0] == 2


def test_unstarted_failure_page_preserves_absent_database(tmp_path: Path, capsys) -> None:
    config = _task(tmp_path)
    empty = _page(config, capsys, "--offset", "100")
    assert empty == {"failures": [], "total": 0, "offset": 100, "limit": 100,
                     "truncated": False, "next_offset": None}
    assert not (tmp_path / "work" / "state.sqlite3").exists()


@pytest.mark.parametrize(("flag", "value"), [("--offset", "-1"), ("--limit", "1001"), ("--run-id", "not-a-run")])
def test_failure_page_rejects_invalid_options(tmp_path: Path, capsys, flag: str, value: str) -> None:
    config = _task(tmp_path)
    with pytest.raises(SystemExit) as rejected:
        _page(config, capsys, flag, value)
    bad = json.loads(capsys.readouterr().out)
    assert not bad["ok"] and rejected.value.code == bad["exit_code"] != 0
    assert flag[2:] in bad["error"]["message"]
    assert not (tmp_path / "work" / "state.sqlite3").exists()
