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


@pytest.mark.parametrize("engine", ["playwright", "selenium"])
@pytest.mark.parametrize("case", ["late", "already", "failed", "idle", "cursor", "timeout", "cancel"])
def test_real_driver_scroll_business_progress(tmp_path, engine, case):
    """Exercise the production scroll action, not a wait in a fake adapter."""
    from omnicrawler.core.models import CrawlRequest
    from omnicrawler.extraction.extractors import HTMLProcessor
    from omnicrawler.fetching.browser_fetcher import BrowserFetcher

    if engine == "selenium" and not os.environ.get("OMNICRAWL_SELENIUM_DRIVER"):
        pytest.skip("requires local ChromeDriver")
    from omnicrawler.core.errors import TaskStoppedError
    from omnicrawler.runtime.run_control import RunControl

    # The count never changes. An unrelated earlier response settles first,
    # the declared end appears before the title, and background polling persists.
    page = b"""<!doctype html><meta charset=utf-8>
    <div id="list" style="height:160px; overflow:auto">
    <article style="height:2300px" data-id="A"><h2>First</h2><span>Label</span></article></div>
    <p id="cursor">one</p><p id="end" hidden>Done</p><p id="error" hidden>Unavailable</p>
    <script>
    const kind='CASE', item=document.querySelector('article'), end=document.querySelector('#end');
    const list=document.querySelector('#list'), title=document.querySelector('h2');
    if(kind!=='failed')list.style.height='auto';
    if(kind==='already')end.hidden=false;
    function advance(){
      if(kind==='idle')return;
      if(kind==='cancel'||kind==='timeout'){
        title.textContent='Pending';fetch('/'+kind);return;
      }
      if(kind==='cursor'){
        const cursor=document.querySelector('#cursor');
        if(cursor.textContent==='one'){cursor.textContent='two';item.style.height='3100px';}
        else end.hidden=false;
        return;
      }
      if(kind==='already'){title.textContent='Unnecessary scroll'; return;}
      if(kind==='failed'){
        fetch('/last').then(r=>{if(!r.ok){
          document.querySelector('#error').hidden=false;end.hidden=false;
        }});return;
      }
      item.dataset.id='B';title.textContent='Pending';
      document.querySelector('#cursor').textContent='two';
      fetch('/slow').then(r=>r.text()).then(t=>{title.textContent=t;});
      fetch('/fast').then(()=>{end.hidden=false;});
      setInterval(()=>{fetch('/poll');},180);
    }
    (kind==='failed'?list:window).addEventListener('scroll',advance,{once:kind!=='cursor'});
    </script>""".replace(b"CASE", case.encode())
    visited = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            import time

            visited.append(self.path)
            if self.path == "/cancel":
                RunControl(tmp_path / "work").request_stop()
            if self.path == "/slow":
                time.sleep(1.15)
            data = page if self.path == "/" else b"Second"
            self.send_response(503 if self.path == "/last" else 200)
            self.send_header("Content-Type", "text/html" if self.path == "/" else "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/"
            path = tmp_path / "project.yaml"
            signals = {"identity_attribute": "data-id", "required_selector": "h2", "text_not": "Pending",
                       "end_selector": "#end", "error_selector": "#error", "timeout_ms": 3200}
            browser = {"engine": engine, "headless": True, "pool_size": 1, "wait_until": "domcontentloaded"}
            if case == "failed":
                browser["collection"] = {**signals, "container_selector": "#list", "item_selector": "article"}
            else:
                browser["actions"] = [{"action": "scroll_bottom", "times": 2 if case == "cursor" else 1}]
                if case == "timeout":
                    browser["render_timeout_ms"] = 1400
                browser["readiness"] = {**signals, "selector": "article", "stable_ms": 30,
                                        "scroll_progress": True, "cursor_selector": "#cursor", "progress_timeout_ms": 700}
            path.write_text(yaml.safe_dump({
                "project": {"name": "progress", "workspace": str(tmp_path / "work")},
                "source": {"kind": "browser", "seeds": [url]},
                "http": {"allow_private_network": True, "delay_seconds": 0, "selenium_watchdog_seconds": 15},
                "egress": {"allowed_domains": ["127.0.0.1"]},
                "browser": browser,
                "extract": {"mode": "html", "item_selector": "article",
                            "fields": {"title": {"selector": "h2"}}},
            }), encoding="utf-8")
            config = load_config(path)
            with BrowserFetcher(config) as fetcher:
                if case in {"timeout", "cancel"}:
                    with pytest.raises(TimeoutError if case == "timeout" else TaskStoppedError):
                        fetcher.fetch(CrawlRequest(url, render=True))
                    assert visited.count("/") == 1 and "/" + case in visited
                    return
                result = fetcher.fetch(CrawlRequest(url, render=True))
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert "renderer_fallback" not in result.meta
    records = HTMLProcessor(config).process(result).records
    expected = ("B", "Second") if case == "late" else ("A", "First")
    assert [record.data["title"] for record in records] == [expected[1]]
    assert f'data-id="{expected[0]}"'.encode() in result.body
    if case == "failed":
        assert visited.count("/last") == 1
        assert result.meta["collection"]["stop_reason"] == "declared_error"
        assert result.meta["collection"]["completeness"] == "partial"
    elif case == "idle":
        assert result.meta["data_readiness"]["stop_reason"] == "no_progress"
        assert result.meta["collection"]["completeness"] == "partial"
    else:
        assert result.meta["data_readiness"]["stop_reason"] == "declared_end"
        assert result.meta["data_readiness"]["scrolls"] == {"cursor": 2, "late": 1, "already": 0}[case]
        if case == "late":
            assert "/fast" in visited and "/slow" in visited and "/poll" in visited
