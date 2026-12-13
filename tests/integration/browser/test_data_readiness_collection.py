import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline

pytestmark = pytest.mark.skipif(os.environ.get("OMNICRAWL_BROWSER_TESTS") != "1", reason="requires local Chromium")


@pytest.mark.parametrize("expected_count", [4, 5])
def test_real_pipeline_collects_virtual_records_and_waits_for_data(tmp_path, expected_count):
    html = """<html><body><div id="list" style="height:100px;overflow:auto"></div>
    <div id="end" style="display:none">End</div><script>
    const list=document.querySelector('#list'); let batch=0;
    function render(){list.innerHTML=[batch*2+1,batch*2+2].map(i=>
      `<article data-id="${i}" style="height:160px"><h2>Item ${i}</h2></article>`).join('');}
    setTimeout(render,150);
    setInterval(()=>{if(batch===0 && list.scrollTop>0){batch=1;render();document.querySelector('#end').style.display='block';}},20);
    </script></body></html>"""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(html.encode())
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    path = tmp_path / "project.yaml"
    path.write_text(yaml.safe_dump({
        "project": {"name": "virtual", "workspace": str(tmp_path / "work")},
        "source": {"kind": "browser", "seeds": [f"http://127.0.0.1:{server.server_port}/"]},
        "http": {"allow_private_network": True, "respect_robots": False, "delay_seconds": 0},
        "crawl": {"max_depth": 0},
        "browser": {"wait_until": "domcontentloaded", "readiness": {"selector": "article", "min_count": 2, "stable_ms": 0},
                    "collection": {"item_selector": "article", "container_selector": "#list", "identity_attribute": "data-id",
                                   "end_selector": "#end", "expected_count": expected_count, "pause_ms": 100, "max_steps": 10}},
        "extract": {"mode": "html", "item_selector": "article", "fields": {"title": {"selector": "h2"}}},
    }), encoding="utf-8")
    try:
        with Pipeline(load_config(path)) as pipeline:
            summary = pipeline.run()
            rows = pipeline.state.rows("SELECT data_json FROM records WHERE run_id=?", (summary["run_id"],))
            import json
            assert {json.loads(row["data_json"])["title"] for row in rows} == {"Item 1", "Item 2", "Item 3", "Item 4"}
            checkpoints = pipeline.state.rows("SELECT status FROM stage_checkpoints WHERE run_id=? AND stage='discover'", (summary["run_id"],))
            assert checkpoints
            if expected_count == 4:
                assert all(row["status"] == "succeeded" for row in checkpoints)
            else:
                assert all(row["status"] != "succeeded" for row in checkpoints)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("engine", ["playwright", "selenium"])
def test_loading_placeholder_is_not_a_virtual_record(tmp_path, engine):
    """A fixed-size DOM exposes the next IDs before their business fields arrive."""
    from omnicrawler.core.models import CrawlRequest
    from omnicrawler.extraction.extractors import HTMLProcessor
    from omnicrawler.extraction.html_tools import node_attr, parse_html, select_nodes
    from omnicrawler.fetching.browser_fetcher import BrowserFetcher

    if engine == "selenium" and not os.environ.get("OMNICRAWL_SELENIUM_DRIVER"):
        pytest.skip("requires local ChromeDriver")
    html = b"""<html><body>
    <div id="list" style="height:90px;overflow:auto">
      <article data-id="1" style="height:120px"><h2>Item 1</h2></article>
      <article data-id="2" style="height:120px"><h2>Item 2</h2></article>
    </div><p id="busy" hidden>Loading</p><p id="end" hidden>End</p>
    <script>
    const list=document.querySelector('#list'), busy=document.querySelector('#busy');
    const poll=setInterval(()=>{
      if(list.scrollTop===0)return;
      clearInterval(poll);
      busy.hidden=false;
      document.querySelector('#end').hidden=false;
      const rows=list.querySelectorAll('article');
      rows.forEach((row,i)=>{row.dataset.id=i+3;row.firstChild.textContent='Pending';});
      setTimeout(()=>{
        rows.forEach((row,i)=>{row.firstChild.textContent='Item '+(i+3);});
        busy.hidden=true;
      },350);
    },10);
    </script></body></html>"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/"
            path = tmp_path / "project.yaml"
            path.write_text(yaml.safe_dump({
                "project": {"name": "pending-rows", "workspace": str(tmp_path / "work")},
                "source": {"kind": "browser", "seeds": [url]},
                "http": {"allow_private_network": True, "delay_seconds": 0, "selenium_watchdog_seconds": 15},
                "egress": {"allowed_domains": ["127.0.0.1"]},
                "browser": {"engine": engine, "headless": True, "wait_until": "domcontentloaded",
                            "collection": {"item_selector": "article", "container_selector": "#list",
                                           "identity_attribute": "data-id", "hidden_selector": "#busy",
                                           "end_selector": "#end", "expected_count": 4, "max_steps": 5,
                                           "stagnant_steps": 2, "pause_ms": 50, "timeout_ms": 3000}},
                "extract": {"mode": "html", "item_selector": "article", "fields": {"title": {"selector": "h2"}}},
            }), encoding="utf-8")
            config = load_config(path)
            with BrowserFetcher(config) as fetcher:
                result = fetcher.fetch(CrawlRequest(url, render=True))
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert "renderer_fallback" not in result.meta
    rows = select_nodes(parse_html(result.body.decode("utf-8")), "article")
    assert [node_attr(row, "data-id") for row in rows] == ["1", "2", "3", "4"]
    titles = [record.data["title"] for record in HTMLProcessor(config).process(result).records]
    assert titles == ["Item 1", "Item 2", "Item 3", "Item 4"], result.meta["collection"]
    assert result.meta["collection"]["stop_reason"] == "declared_end"
    assert result.meta["collection"]["completeness"] == "complete"
