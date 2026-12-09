"""Offline public CLI tests: page delivery is a separate, post-run opt-in."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.services.page_markdown_stage import retry_auto_delivery

_SECTIONS = ["Introduction", "Methods", "Readings", "Result A", "Result B", "Conclusion"]
_NOISE = ["menu-noise", "advert-noise", "sidebar-noise", "footer-noise"]


def _task(root, setting=None):
    html = (
        '<!doctype html><html class="vector-feature-language-in-main-menu-disabled"><body>'
        '<nav>menu-noise</nav><main><article><h1>Demo</h1>'
    ) + "".join(
        f"<h2>{title}</h2><p>Value: {number}</p>" for number, title in enumerate(_SECTIONS)
    ) + (
        "<p>Contact reader@example.invalid</p><p><a href='https://example.invalid/manual'>Manual</a></p>"
        "<pre><code>x = 1</code></pre><table><tr><th>A</th></tr><tr><td>0</td></tr>"
        "<tr><td>10<br>20</td></tr></table>"
        "<div class='ad-slot'>advert-noise</div></article></main>"
        "<aside>sidebar-noise</aside><footer>footer-noise</footer></body></html>"
    )
    (root / "article.html").write_text(html, encoding="utf-8")
    config = {"project": {"name": "Pages", "root": ".", "workspace": "work"},
              "source": {"kind": "file", "local_files": ["article.html"]},
              "extract": {"mode": "html", "fields": {"title": {"selector": "h1", "type": "text"}}},
              "outputs": {"jsonl": True, "csv": True, "xlsx": False}}
    if setting is not None:
        config["outputs"]["page_markdown"] = setting
    path = root / "job.yaml"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _run(path, capsys):
    with pytest.raises(SystemExit) as exited:
        main(["run", "-c", str(path), "--json"])
    assert exited.value.code == 0
    # Existing `run --json` wraps a short human summary followed by the JSON result.
    envelope = json.loads(capsys.readouterr().out)
    if "run_id" in envelope:
        return envelope
    assert envelope["ok"] is True
    _, delimiter, payload = envelope["output"].partition("\n{")
    assert delimiter
    return json.loads("{" + payload)


def _db(path, run_id):
    with sqlite3.connect(path / "work" / "state.sqlite3") as conn:
        row = conn.execute("SELECT status,finished_at,summary_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return row[0], row[1], json.loads(row[2])


def test_opt_in_cli_writes_readable_file_from_terminal_run_and_proves_its_bytes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    path = _task(tmp_path, True)
    result = _run(path, capsys)
    rid = result["run_id"]
    receipt = result["page_markdown"]
    assert result["status"] == receipt["status"] == "succeeded"
    assert receipt["run"]["id"] == rid and receipt["run"]["status"] == "succeeded"
    assert receipt["pages"] == 1 and receipt["sources"][0]["selection"] == "article"
    artifact = tmp_path / "work" / "output" / f"pages-{rid}.md"
    assert Path(receipt["output"]) == artifact
    contents = artifact.read_bytes()
    assert receipt["sha256"] == hashlib.sha256(contents).hexdigest()
    doc = contents.decode()
    assert all(f"## {s}" in doc for s in _SECTIONS) and all(s not in doc for s in _NOISE)
    assert "reader@example.invalid" not in doc and "REDACTED:email" in doc
    assert "[Manual](https://example.invalid/manual)" in doc and "x = 1" in doc and "| 0 |" in doc
    assert "| 10 20 |" in doc and "| 1020 |" not in doc
    status, finished_at, stored = _db(tmp_path, rid)
    assert status == "succeeded" and finished_at and stored["page_markdown"] == receipt
    root = artifact.parent
    assert json.loads((root / "records.jsonl").read_bytes())["data"]["title"] == "Demo"
    assert json.loads((root / "pipeline_summary.json").read_bytes())["page_markdown"] == receipt
    with pytest.raises(ValueError, match="仅可重试"):
        retry_auto_delivery(load_config(path), rid, tmp_path / "extra.md")
    assert not (tmp_path / "extra.md").exists()


def test_failed_handoff_keeps_records_and_cli_retries_only_using_archive(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    path = _task(tmp_path, True)
    # Simulate a genuine caller-owned collision, without changing the exporter or converter.
    from omnicrawler.state import StateStore
    original = StateStore.start_run

    def collide(state, *args, **kwargs):
        rid = original(state, *args, **kwargs)
        out = tmp_path / "work" / "output"
        out.mkdir(exist_ok=True)
        (out / f"pages-{rid}.md").write_text("previous", encoding="utf-8")
        return rid

    monkeypatch.setattr(StateStore, "start_run", collide)
    result = _run(path, capsys)
    rid = result["run_id"]
    out = tmp_path / "work" / "output"
    primary = {k: (out / k).read_bytes() for k in ("records.jsonl", "records.csv")}
    status, ended, saved = _db(tmp_path, rid)
    assert result["records"] == 1 and status == "succeeded" and result["errors"] == 0
    assert result["page_markdown"] == saved["page_markdown"]
    assert result["page_markdown"]["status"] == "failed" and result["page_markdown"]["error_type"] == "FileExistsError"
    assert (out / f"pages-{rid}.md").read_text() == "previous"
    (tmp_path / "article.html").unlink()
    recovered = tmp_path / "recovered.md"
    main(["delivery", "page-markdown", "--retry-auto", "-c", str(path), "--run-id", rid, "-o", str(recovered), "--json"])
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "succeeded" and receipt["sha256"] == hashlib.sha256(recovered.read_bytes()).hexdigest()
    assert _db(tmp_path, rid)[:2] == (status, ended) and _db(tmp_path, rid)[2]["page_markdown"] == receipt
    assert primary == {k: (out / k).read_bytes() for k in primary}
    assert (out / f"pages-{rid}.md").read_text() == "previous"


@pytest.mark.parametrize("setting", [None, False])
def test_implicit_or_explicit_off_creates_no_delivery(tmp_path, monkeypatch, capsys, setting):
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    path = _task(tmp_path, setting)
    if setting is None:
        assert "page_markdown" not in load_config(path).raw["outputs"]  # keep existing plan hashes
    result = _run(path, capsys)
    assert "page_markdown" not in result and "page_markdown" not in _db(tmp_path, result["run_id"])[2]
    assert list((tmp_path / "work" / "output").glob("*.md")) == []
    assert (tmp_path / "work" / "output" / "records.csv").is_file()


def test_truthy_string_cannot_enable_whole_page_delivery(tmp_path):
    path = _task(tmp_path, "false")
    with pytest.raises(ValueError, match="outputs.page_markdown"):
        load_config(path)


def test_disabled_archiving_is_not_overridden_to_satisfy_markdown(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    path = _task(tmp_path, True)
    config = json.loads(path.read_text(encoding="utf-8"))
    config["incremental"] = {"archive_raw": False}
    path.write_text(json.dumps(config), encoding="utf-8")
    result = _run(path, capsys)
    assert result["status"] == "succeeded" and result["records"] == 1
    assert result["page_markdown"]["status"] == "failed" and "归档" in result["page_markdown"]["error"]
    assert not list((tmp_path / "work" / "output").glob("*.md"))


def test_automatic_delivery_refuses_field_rules_without_exposing_prose(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    path = _task(tmp_path, True)
    config = json.loads(path.read_text(encoding="utf-8"))
    config["outputs"]["privacy"] = {"rules": [{"path": ["private"], "action": "remove"}]}
    path.write_text(json.dumps(config), encoding="utf-8")
    result = _run(path, capsys)
    assert result["status"] == "succeeded" and result["records"] == 1
    assert result["page_markdown"]["status"] == "failed" and "字段" in result["page_markdown"]["error"]
    assert "reader@example.invalid" not in str(result["page_markdown"])
    assert not list((tmp_path / "work" / "output").glob("*.md"))
    cfg = load_config(path)
    other = tmp_path / "different.yaml"
    other.write_bytes(path.read_bytes())
    with pytest.raises(ValueError, match="原运行"):
        retry_auto_delivery(load_config(other), result["run_id"], tmp_path / "other.md")
    cfg.raw["outputs"]["privacy"] = {"enabled": False}
    rejected = retry_auto_delivery(cfg, result["run_id"], tmp_path / "weaker.md")
    assert rejected["status"] == "failed" and "已改变" in rejected["error"]
    assert not (tmp_path / "weaker.md").exists()


def test_optional_export_failure_preserves_automatic_markdown_and_both_receipts(tmp_path, monkeypatch):
    from omnicrawler.commands import run_task
    from omnicrawler.pipeline import core

    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    path = _task(tmp_path, True)
    config = json.loads(path.read_text(encoding="utf-8"))
    config["outputs"].update(plugin_exporters=["feed-fixture"], optional_plugin_exporters=["feed-fixture"])
    path.write_text(json.dumps(config), encoding="utf-8")
    original_registry = core.build_registry

    def build_registry(*args, **kwargs):
        registry = original_registry(*args, **kwargs)

        def exporter(*_args, **_kwargs):
            raise ValueError("fixture has no Feed channel title")

        registry.register_exporter("feed-fixture", exporter)
        return registry

    monkeypatch.setattr(core, "build_registry", build_registry)
    result = run_task.execute(str(path), "run", strict=True)
    rid = result["run_id"]
    assert result["status"] == "partial_success"
    assert result["export"]["delivery_outcome"]["exporters"]["feed-fixture"]["status"] == "failed"
    assert result["page_markdown"]["status"] == "succeeded"
    assert result["page_markdown"]["run"]["id"] == rid
    assert Path(result["page_markdown"]["output"]).is_file()
    state, _, saved = _db(tmp_path, rid)
    assert state == "partial_success"
    assert saved["page_markdown"] == result["page_markdown"]
    assert saved["export"]["delivery_outcome"] == result["export"]["delivery_outcome"]
