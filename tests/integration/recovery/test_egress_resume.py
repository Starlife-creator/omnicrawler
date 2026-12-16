"""A depleted resume must not consume the next page or publish an empty replacement."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from omnicrawler.services.application_service import ApplicationService


@pytest.mark.parametrize("first_limit", [1, 2])
def test_resume_budget_preserves_delivery_and_pending(tmp_path, first_limit):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            body = b"User-agent: *\nAllow: /\n" if self.path == "/robots.txt" else json.dumps({"item": self.path}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json" if self.path != "/robots.txt" else "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    task = tmp_path / "task.json"
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_port
        base = f"http://127.0.0.1:{port}"
        config: dict[str, dict] = {
            "project": {"name": "budget", "workspace": "work", "task_id": "bounded"},
            "source": {"kind": "rest", "seeds": [base + "/first", base + "/second"]},
            "http": {"engine": "urllib", "allow_private_network": True, "respect_robots": True,
                     "retries": 0, "delay_seconds": 0},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port], "maximum_requests": 2},
            "crawl": {"concurrency": 1, "max_pages": 2, "max_requests": 6},
            "extract": {"mode": "json", "item_path": "$"},
            "outputs": {"jsonl": True, "csv": True, "xlsx": False},
        }
        task.write_text(json.dumps(config), encoding="utf-8")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            first = ApplicationService(task).run(max_pages=first_limit)
            if first_limit == 2:
                assert first["status"] == "failed"
                assert first["records"] == 1
                config["egress"]["maximum_requests"] = 4
                task.write_text(json.dumps(config), encoding="utf-8")
                with pytest.raises(ValueError, match="未交付"):
                    ApplicationService(task).run(resume=True)
                assert calls == ["/robots.txt", "/first"]
                return
            assert first["status"] == "succeeded"
            assert calls == ["/robots.txt", "/first"]
            output = tmp_path / "work" / "output"
            original = {p: p.read_bytes() for p in output.iterdir() if p.is_file()}
            assert output / "records.csv" in original
            config["project"]["task_id"] = "other"
            task.write_text(json.dumps(config), encoding="utf-8")
            with pytest.raises(ValueError, match="队列归属"):
                ApplicationService(task).run(resume=True)
            config["project"]["task_id"] = "bounded"
            config["egress"].update(maximum_requests=0, maximum_bytes=1000)
            task.write_text(json.dumps(config), encoding="utf-8")
            with pytest.raises(ValueError, match="清除已有"):
                ApplicationService(task).run(resume=True)
            config["egress"]["maximum_requests"] = 2
            task.write_text(json.dumps(config), encoding="utf-8")
            for _ in range(2):
                stopped = ApplicationService(task).run(resume=True)
                assert stopped["status"] == "failed"
                assert calls == ["/robots.txt", "/first"]
                assert all(p.read_bytes() == data for p, data in original.items())
                assert stopped["export"]["delivery_outcome"]["reason"] == "egress_limit"
            config["egress"]["maximum_requests"] = 4
            task.write_text(json.dumps(config), encoding="utf-8")
            assert ApplicationService(task).run(resume=True)["status"] == "succeeded"
            assert calls == ["/robots.txt", "/first", "/robots.txt", "/second"]
        finally:
            server.shutdown()
            thread.join(5)
