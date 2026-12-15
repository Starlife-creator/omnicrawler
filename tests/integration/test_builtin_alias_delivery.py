"""Physical normal-run delivery for the explicit host-native alias."""
from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.core.builtin_alias import selected_alias
from omnicrawler.core.models import CrawlRequest
from omnicrawler.core.plugin_references import required_data_plugin_roles
from omnicrawler.state import StateStore

_HTML = "<article><h2>Béta</h2><p>1</p></article><article><h2>東京</h2><p>2</p></article>"
_ALIAS = "transformers: [{name: builtin.copy_missing_alias, builtin: true, options: {source: title, target: title_copy}}]\n"
_CONFIG = """project: {name: builtin_alias, root: ., workspace: work}
source: {kind: file, local_files: [in.html]}
crawl: {concurrency: 1, max_depth: 0, max_pages: 1}
extract:
  mode: html
  item_selector: article
  fields: {title: {selector: h2}, number: {selector: p}}
outputs: {jsonl: true, csv: true, xlsx: false}
plugins: {paths: [], enabled_market_plugins: []}
egress: {enabled: false}
"""


def _run(path: Path) -> int:
    with pytest.raises(SystemExit) as ended:
        main(["--json", "run", "-c", str(path)])
    return ended.value.code


def _read(work: Path) -> list[dict]:
    directory = work / "output"
    rows = [json.loads(line) for line in (directory / "records.jsonl").read_text(encoding="utf-8").splitlines()]
    with (directory / "records.csv").open(encoding="utf-8-sig", newline="") as stream:
        tabular = list(csv.DictReader(stream))
    conn = sqlite3.connect(work / "state.sqlite3")
    try:
        stored = conn.execute(
            "select record_id, source_url, record_type, data_json, evidence_json from records order by rowid"
        ).fetchall()
    finally:
        conn.close()
    assert [(r["record_id"], r["source_url"], r["record_type"], r["data"], r["evidence"]) for r in rows] == [
        (rid, url, kind, json.loads(data), json.loads(evidence)) for rid, url, kind, data, evidence in stored
    ]
    assert [(r["record_id"], r["title"], r["number"], r.get("title_copy")) for r in tabular] == [
        (r["record_id"], r["data"]["title"], r["data"]["number"], r["data"].get("title_copy")) for r in rows
    ]
    return rows


def test_native_alias_explicit_and_old_named_plugin_remains_external():
    assert not selected_alias({"name": "builtin.copy_missing_alias"})
    assert required_data_plugin_roles({"transformers": [{"name": "builtin.copy_missing_alias"}]}) == ("transformers",)
    assert required_data_plugin_roles(
        {"transformers": [{"name": "builtin.copy_missing_alias", "builtin": True}]}
    ) == ()


def test_native_alias_delivers_two_rows_then_one_invalid_row_leaves_every_previous_output(tmp_path, capsys):
    html, task, control = (tmp_path / name for name in ("in.html", "task.yaml", "control.yaml"))
    html.write_text(_HTML, encoding="utf-8")
    task.write_text(_CONFIG + _ALIAS, encoding="utf-8")
    control.write_text(_CONFIG.replace("workspace: work", "workspace: control"), encoding="utf-8")

    assert _run(control) == 0
    assert _run(task) == 0
    capsys.readouterr()
    work = tmp_path / "work"
    original, changed = _read(tmp_path / "control"), _read(work)
    assert [r["data"]["title_copy"] for r in changed] == ["Béta", "東京"]
    for left, right in zip(original, changed, strict=True):
        assert right["data"] == {**left["data"], "title_copy": left["data"]["title"]}
        assert type(right["data"]["title_copy"]) is str
        for key in ("source_url", "record_type", "request_fingerprint"):
            assert right[key] == left[key]
        for key in ("title", "number", "item", "_quality"):
            assert right["evidence"][key] == left["evidence"][key]
        assert "title_copy" not in right["evidence"]

    def snapshot():
        return {p.name: p.read_bytes() for p in (work / "output").iterdir() if p.is_file()}

    prior = snapshot()
    html.write_text("<article><h2>good</h2><p>1</p></article><article><p>missing title</p></article>", encoding="utf-8")
    rc = _run(task)
    assert rc != 0
    assert json.loads(capsys.readouterr().out)["error"]["is_retryable"] is False
    assert snapshot() == prior
    assert _read(work) == changed

    with sqlite3.connect(work / "state.sqlite3") as db:
        assert db.execute(
            "select count(*) from records r join runs t using(run_id) where t.status='failed'"
        ).fetchone() == (0,)

    for target in ("number", "Record_ID"):
        task.write_text(_CONFIG + _ALIAS.replace("target: title_copy", f"target: {target}"), encoding="utf-8")
        assert _run(task) != 0
        assert snapshot() == prior


def test_native_alias_never_claims_unrelated_old_frontier(tmp_path, capsys):
    task = tmp_path / "task.yaml"
    (tmp_path / "in.html").write_text(_HTML, encoding="utf-8")
    task.write_text(_CONFIG + _ALIAS, encoding="utf-8")
    assert _run(task) == 0
    capsys.readouterr()
    workspace = tmp_path / "work"
    snapshot = {p.name: p.read_bytes() for p in (workspace / "output").iterdir() if p.is_file()}
    with StateStore(workspace / "state.sqlite3") as state:
        state.enqueue(CrawlRequest((tmp_path / "old.html").as_uri(), priority=100))
        pending = state.rows("SELECT * FROM frontier ORDER BY id")
    assert _run(task) != 0
    assert json.loads(capsys.readouterr().out)["error"]["is_retryable"] is False
    with StateStore(workspace / "state.sqlite3") as state:
        assert state.rows("SELECT * FROM frontier ORDER BY id") == pending
    assert {p.name: p.read_bytes() for p in (workspace / "output").iterdir() if p.is_file()} == snapshot


@pytest.mark.parametrize("html", (
    _HTML * 65,
    f"<article><h2>{'é' * 513}</h2><p>1</p></article>",
))
def test_native_alias_rejects_row_and_utf8_byte_overflow(tmp_path, html):
    task = tmp_path / "task.yaml"
    (tmp_path / "in.html").write_text(html, encoding="utf-8")
    task.write_text(_CONFIG + _ALIAS, encoding="utf-8")
    assert _run(task) != 0
    assert not (tmp_path / "work" / "output" / "records.csv").exists()
