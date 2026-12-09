"""One explicit built-in preset, no changes to old tasks, two distinct outputs."""
import hashlib
import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from omnicrawler import cli
from omnicrawler.core.config import load_config
from omnicrawler.core.runtime_paths import application_dir
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.component_install import install_catalog_recipe
from omnicrawler.services.component_market_inventory import local_market_components
from omnicrawler.state import StateStore

PRESET = "recipes/article-markdown"
PAGE = Path(__file__).resolve().parents[2] / "fixtures" / "source_quality" / "article-markdown-preset.html"
START = "The greenhouse team recorded steady temperatures"
END = "现场小组复核了三个温室的读数，结果相互吻合。"
NOISE = ("NAV-ONLY", "SPONSOR-ONLY", "FOOTER-ONLY")


@pytest.fixture
def page_url():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/robots.txt":
                content_type, body = "text/plain", b"User-agent: *\nAllow: /\n"
            elif self.path == "/article.html":
                content_type, body = "text/html; charset=utf-8", PAGE.read_bytes()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        runner = threading.Thread(target=server.serve_forever, daemon=True)
        runner.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/article.html"
        finally:
            server.shutdown()
            runner.join(timeout=5)


def render(tmp_path, template_id, url):
    path = tmp_path / (template_id.rsplit("/", 1)[1] + ".yaml")
    cli.main(["templates", "render", template_id, "--set", f"seed_url={url}", "--output", str(path)])
    return path


def loopback_task(tmp_path, monkeypatch, url):
    monkeypatch.chdir(tmp_path)
    path = render(tmp_path, PRESET, url)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    # The only test-specific permission allows fetching this fixture's local
    # HTTP server. Keep extractor, archive, privacy and both outputs untouched.
    raw["http"]["allow_private_network"] = True
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


def test_preset_is_listed_and_does_not_change_legacy_single_page(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cli.main(["--json", "templates", "list", "--query", PRESET])
    listing = json.loads(capsys.readouterr().out)
    assert [row["id"] for rows in listing["categories"].values() for row in rows] == [PRESET]
    new = load_config(render(tmp_path, PRESET, "https://example.invalid/page"))
    old = load_config(render(tmp_path, "generic/single-page", "https://example.invalid/page"))
    assert new.section("extract").get("extractor") == "component-article"
    assert not new.section("extract").get("fields")
    assert new.section("outputs")["page_markdown"] is True
    assert new.section("incremental")["archive_raw"] is True
    assert old.section("extract").get("extractor") != "component-article"
    assert not old.section("outputs").get("page_markdown")


def test_preset_missing_component_cannot_pass_as_article_extraction(tmp_path, monkeypatch, page_url):
    path = loopback_task(tmp_path, monkeypatch, page_url)
    config = load_config(path)
    result = ApplicationService(path).run()
    assert result["records"] == 0 and result["errors"] > 0
    with StateStore(config.workspace / "state.sqlite3") as db:
        assert any("extract-article" in str(dict(row)) for row in db.rows("SELECT * FROM errors"))


def test_official_article_preset_delivers_record_and_independent_markdown(tmp_path, monkeypatch, page_url):
    wheel_cache = os.environ.get("OMNI_TEST_ARTICLE_WHEEL_CACHE")
    if not wheel_cache:
        pytest.skip("official original wheels are not available in the offline cache")
    path = loopback_task(tmp_path, monkeypatch, page_url)
    config = load_config(path)
    entry, = [entry for entry in local_market_components() if entry["id"] == "extract-article"]
    by_url = {a["url"]: Path(wheel_cache) / a["sha256"] for a in entry["artifacts"]}
    install_catalog_recipe(str(application_dir() / "market"), entry["recipe_file"], entry["recipe_digest"],
                           config.root / "components", downloader=lambda url, dest: shutil.copyfile(by_url[url], dest))
    result = ApplicationService(path).run()
    assert result["status"] == "succeeded" and (result["records"], result["errors"]) == (1, 0)
    with StateStore(config.workspace / "state.sqlite3") as db:
        row, = db.rows("SELECT data_json, evidence_json FROM records")
        body = json.loads(row["data_json"])
        proof = json.loads(row["evidence_json"])["article_extraction"]
    exported = json.loads(Path(result["export"]["files"]["jsonl"]).read_bytes())
    assert body == exported["data"]
    assert START in body["text"] and END in body["text"] and all(n not in body["text"] for n in NOISE)
    assert proof["component"] == "extract-article" and proof["recipe_digest"] == entry["recipe_digest"]
    assert proof["input_sha256"] == hashlib.sha256(PAGE.read_bytes()).hexdigest()
    receipt = result["page_markdown"]
    assert receipt["status"] == "succeeded" and receipt["pages"] == 1
    artifact = Path(receipt["output"]).read_bytes()
    assert hashlib.sha256(artifact).hexdigest() == receipt["sha256"]
    markdown = artifact.decode()
    assert all(t in markdown for t in ("## Measurements", "## Findings", START, END))
    assert all(n not in markdown for n in NOISE)
