"""Real long-polling: event boundaries must survive storage and normal delivery."""
from __future__ import annotations

import csv
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore


def test_long_poll_delivers_every_event_including_a_repeated_payload(tmp_path: Path) -> None:
    messages = [["A1", "A2"], ["B1", "B2"], ["B1", "B2"]]
    expected = [item for message in messages for item in message]
    calls: list[str] = []

    class Feed(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/events" or len(calls) >= len(messages):
                self.send_error(404)
                return
            message = messages[len(calls)]
            calls.append(self.path)
            body = json.dumps({"rows": [{"label": item} for item in message]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Feed) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/events"
            task = tmp_path / "stream.json"
            task.write_text(json.dumps({
                "project": {"name": "stream", "root": ".", "workspace": "work"},
                "source": {"kind": "long_poll", "seeds": [url], "max_messages": len(messages)},
                "http": {"allow_private_network": True, "respect_robots": False, "delay_seconds": 0, "retries": 0},
                "extract": {"mode": "json", "item_path": "$.rows[*]", "deduplicate_by": []},
                "outputs": {"jsonl": True, "csv": True, "xlsx": False},
            }), encoding="utf-8")
            result = ApplicationService(task).run()
        finally:
            server.shutdown()
            thread.join(timeout=5)

    assert result["status"] == "succeeded" and calls == ["/events"] * len(messages)
    run = result["run_id"]
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        responses = state.rows("SELECT request_fingerprint FROM responses WHERE run_id=?", (run,))
        records = state.rows(
            "SELECT record_id, request_fingerprint, data_json FROM records WHERE run_id=? ORDER BY rowid", (run,),
        )
    assert len(responses) == len(messages)
    assert {r["request_fingerprint"] for r in responses + records} == {responses[0]["request_fingerprint"]}
    files = result["export"]["files"]
    lines = [json.loads(line) for line in Path(files["jsonl"]).read_text("utf-8").splitlines()]
    with Path(files["csv"]).open(encoding="utf-8-sig", newline="") as stream:
        flat = list(csv.DictReader(stream))
    assert [json.loads(r["data_json"])["label"] for r in records] == expected
    assert [r["data"]["label"] for r in lines] == [r["label"] for r in flat] == expected
    assert [r["record_id"] for r in lines] == [r["record_id"] for r in records]
    assert result["records"] == len({r["record_id"] for r in records}) == len(expected)
