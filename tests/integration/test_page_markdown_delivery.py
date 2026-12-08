"""Local files through the real Pipeline, then the same delivery command a recipient can use."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.page_markdown_delivery import export_page_markdown

_ARTICLE = """<!doctype html><html><head><title>Site shell title</title></head><body>
<header>Top toolbar</header><nav>Catalogue menu</nav>
<main><p>Promotional lead outside article.</p><article><header><h1>Climate report</h1></header>
<input type="search" value="hidden fixture"><section><h2>Method</h2>
<p>Read <a href="https://example.invalid/method">the method</a> and
<a href="https://example.invalid/private?token=SYNTHKEY">signed link</a>.</p>
<p>Reviewed by reader@example.invalid.</p>
<pre><code>for item in rows:
    use(item)
```
</code></pre><table><tr><th>Station</th><th>Rain</th></tr><tr><td>A|B</td><td>0</td></tr></table>
<div class="w3-sidebar">Distracting sidebar</div><div hidden>Internal hidden</div>
<div role="navigation">More menu</div><script>activeNoise()</script>
<img src="https://example.invalid/pixel.png" alt="Chart A"><p>End of article.</p>
</section></article></main><footer>Legal boilerplate</footer></body></html>"""


def _run(tmp_path, monkeypatch, *, archive=True):
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    samples = {"report.html": _ARTICLE, "note.html": "<body><header>Global masthead</header><h1>Field note</h1><p>Second page.</p></body>"}
    for name, source in samples.items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    config = tmp_path / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "Pages", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": list(samples)},
        "extract": {"mode": "html", "fields": {"title": {"selector": "h1", "type": "text"}}},
        "incremental": {"archive_raw": archive},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }), encoding="utf-8")
    result = ApplicationService(config).run()
    assert (result["status"], result["records"]) == ("succeeded", 2)
    return config, result["run_id"]


def test_run_then_export_clean_pages_and_select_one_record(tmp_path: Path, monkeypatch, capsys):
    config, run_id = _run(tmp_path, monkeypatch)
    output = tmp_path / "work" / "output"
    assert list(output.glob("*.md")) == []
    original = (output / "records.jsonl").read_bytes()
    records = {row["data"]["title"]: row for row in map(json.loads, original.splitlines())}
    assert set(records) == {"Climate report", "Field note"}
    page = tmp_path / "pages.md"
    main(["delivery", "page-markdown", "-c", str(config), "--run-id", run_id, "-o", str(page), "--json"])
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["pages"] == 2 and receipt["sha256"] == hashlib.sha256(page.read_bytes()).hexdigest()
    assert {source["selection"] for source in receipt["sources"]} == {"article", "body-fallback"}
    text = page.read_text(encoding="utf-8")
    for needed in ("# Climate report", "## Method", "# Field note", "Second page.", "End of article.",
                   "[the method](https://example.invalid/method)", "signed link", "REDACTED:email",
                   "````\nfor item in rows:\n    use(item)\n```\n````", "| Station | Rain |\n| --- | --- |\n| A\\|B | 0 |", "Chart A"):
        assert needed in text
    for excluded in ("Site shell", "Top toolbar", "Promotional", "Catalogue menu", "activeNoise", "pixel.png",
                     "Distracting", "Global masthead", "More menu", "SYNTHKEY", "Internal hidden",
                     "Legal boilerplate", "reader@example", str(tmp_path)):
        assert excluded not in text
    assert len([line for line in text.splitlines() if line.startswith("> 来源：")]) == 2
    assert (output / "records.jsonl").read_bytes() == original
    # No network or original source is needed for a second delivery; only this run's verified archive.
    (tmp_path / "report.html").unlink()
    one = tmp_path / "one.md"
    main(["delivery", "page-markdown", "-c", str(config), "--run-id", run_id, "--record-id",
          records["Climate report"]["record_id"], "-o", str(one), "--json"])
    assert json.loads(capsys.readouterr().out)["pages"] == 1
    assert "Field note" not in one.read_text(encoding="utf-8")
    with pytest.raises(FileExistsError):
        export_page_markdown(load_config(config), one, run_id)


def test_no_raw_does_not_fallback_to_refetch_or_leave_empty_artifact(tmp_path, monkeypatch):
    config, run_id = _run(tmp_path, monkeypatch, archive=False)
    output = tmp_path / "not-created.md"
    with pytest.raises(ValueError, match="本地归档"):
        export_page_markdown(load_config(config), output, run_id)
    assert not output.exists()


def test_tampered_archive_and_field_redactions_fail_closed(tmp_path, monkeypatch):
    config, run_id = _run(tmp_path, monkeypatch)
    cfg = load_config(config)
    with sqlite3.connect(cfg.workspace / "state.sqlite3") as db:
        raw = Path(db.execute("SELECT raw_path FROM responses WHERE run_id=? LIMIT 1", (run_id,)).fetchone()[0])
    raw.write_bytes(b"X" * raw.stat().st_size)
    target = tmp_path / "must-not-exist.md"
    with pytest.raises(ValueError, match="SHA-256"):
        export_page_markdown(cfg, target, run_id)
    cfg.raw["outputs"]["privacy"] = {"rules": [{"path": ["private"], "action": "remove"}]}
    with pytest.raises(ValueError, match="逐字段脱敏"):
        export_page_markdown(cfg, target, run_id)
    assert not target.exists()


def test_output_budget_is_explicit_not_a_truncated_markdown(tmp_path, monkeypatch):
    config, run_id = _run(tmp_path, monkeypatch)
    monkeypatch.setattr("omnicrawler.services.page_markdown_delivery._MAX_WRITE", 50)
    target = tmp_path / "must-not-exist.md"
    with pytest.raises(ValueError, match="合计输出限额"):
        export_page_markdown(load_config(config), target, run_id)
    assert not target.exists()


def test_same_source_is_not_repeated_for_two_records_and_skipped_json_is_labeled(tmp_path, monkeypatch):
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    (tmp_path / "rows.html").write_text("<main><article><b>A</b></article><article><b>B</b></article></main>", encoding="utf-8")
    (tmp_path / "other.json").write_text('{"id": 1}', encoding="utf-8")
    config = tmp_path / "mixed.yaml"
    config.write_text(json.dumps({
        "project": {"name": "Mixed", "root": ".", "workspace": "mixed"},
        "source": {"kind": "file", "local_files": ["rows.html", "other.json"]},
        "extract": {"mode": "auto", "item_selector": "article", "fields": {"id": {"selector": "b", "path": "id"}}},
        "outputs": {"jsonl": True, "xlsx": False},
    }), encoding="utf-8")
    result = ApplicationService(config).run()
    assert result["status"] == "succeeded"
    cfg = load_config(config)
    with sqlite3.connect(cfg.workspace / "state.sqlite3") as db:
        counts = db.execute("SELECT count(*) FROM records WHERE run_id=? GROUP BY request_fingerprint",
                            (result["run_id"],)).fetchall()
    assert sorted(row[0] for row in counts) == [1, 2]
    target = tmp_path / "mixed.md"
    receipt = export_page_markdown(cfg, target, result["run_id"])
    assert receipt["pages"] == 1 and receipt["skipped"] == {"not_html": 1}
    assert target.read_text(encoding="utf-8").count("> 来源：") == 1
