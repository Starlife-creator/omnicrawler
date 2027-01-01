"""A template may cite only a real succeeded formal delivery, never a sample run."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.templates.capture import capture
from omnicrawler.templates.formal_receipt import FORMAL_RECEIPT_KIND, seal_formal_run


@pytest.fixture
def api(tmp_path, monkeypatch):
    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            request = urlsplit(self.path)
            if request.path == "/robots.txt":
                body, kind = b"User-agent: *\nAllow: /\n", "text/plain"
            elif request.path == "/items":
                cursor = parse_qs(request.query).get("cursor", [""])[0]
                item = {"id": 2 if cursor == "last" else 1, "value": "v" + str(cursor or "0")}
                page = {"items": [item], "next": None if cursor else "last"}
                body, kind = json.dumps(page).encode(), "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    monkeypatch.chdir(tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/items"
        raw = {"project": {"name": "formal-test", "root": ".", "workspace": str(tmp_path / "work")},
               "source": {"kind": "rest", "seeds": [url], "params": {"limit": 1},
                          "pagination": {"type": "cursor", "next_path": "$.next", "parameter": "cursor"}},
               "http": {"allow_private_network": True, "delay_seconds": 0, "retries": 0},
               "crawl": {"max_pages": 5},
               "extract": {"mode": "json", "item_path": "$.items[*]",
                           "fields": {"id": {"path": "id"}, "value": {"path": "value"}}},
               "outputs": {"jsonl": True, "csv": True, "xlsx": False}}
        task = tmp_path / "task.yaml"
        task.write_text(yaml.safe_dump(raw), encoding="utf-8")
        yield task, url
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_formal_run_receipt_binds_delivery_and_rejects_sample(api, tmp_path: Path) -> None:
    task, _url = api
    result = ApplicationService(task).run()
    assert result["status"] == "succeeded" and result["records"] == 2
    config = load_config(task)
    receipt_path = tmp_path / "original-receipt.json"
    sealed = seal_formal_run(config, result["run_id"], receipt_path)
    assert sealed["producer_run_id"] == result["run_id"] and sealed["records"] == 2
    template_path = tmp_path / "templates" / "formal.yaml"
    info = capture(config, receipt_path, template_path, template_id="test/formal-run")
    assert info["reference_kind"] == "formal_delivery"
    template = yaml.safe_load(template_path.read_text(encoding="utf-8"))["template"]
    reference = template["acceptance_reference"]
    assert reference["kind"] == FORMAL_RECEIPT_KIND
    assert reference["producer_run_id"] == result["run_id"] == reference["run_id"]
    assert reference["delivery_sha256"] == sealed["delivery_sha256"]
    assert reference["historical_reference_only"] is True
    # A fresh sample run is not the formal producer and cannot be sealed as one.
    sample = ApplicationService(task).sample(pages=2)
    sample_run = sample["sample"].get("run_id") or sample.get("run_id")
    if sample_run:
        with pytest.raises(ValueError, match="正式运行|找不到"):
            seal_formal_run(config, sample_run, tmp_path / "sample-receipt.json")
    # A changed delivery byte makes the receipt refuse to bind.
    records = config.workspace / "output" / "records.jsonl"
    original = records.read_bytes()
    records.write_bytes(original + b"\n")
    with pytest.raises(ValueError, match="正式交付"):
        seal_formal_run(config, result["run_id"], tmp_path / "tampered-receipt.json")
    records.write_bytes(original)
    # A receipt whose producer ID was altered is refused by capture.
    bad = json.loads(receipt_path.read_text(encoding="utf-8"))
    bad["producer_run_id"] = "0" * 32
    bad_path = tmp_path / "bad-receipt.json"
    bad_path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError, match="生产者运行 ID"):
        capture(config, bad_path, tmp_path / "templates" / "bad.yaml", template_id="test/bad")
