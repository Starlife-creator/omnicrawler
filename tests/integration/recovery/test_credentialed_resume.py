"""B2-1 端到端：带凭据头的请求在 resume 时**不得被重抓**。

这条守卫跑的是真实链路（本地 HTTP 服务 + ApplicationService.run + resume），
不是只看 StateStore：缺陷的真实表现是「运行报 succeeded，但每次 resume 都重抓整站」。

判据：
  1. 带 Authorization 的种子跑一轮 → 行进入 done；
  2. resume 再跑一轮 → 站点**不再收到任何请求**（hits 不增长）；
  3. frontier 里没有 in_progress 残留。
"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

SECRET = "Bearer END-TO-END-SECRET"


class Site(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.server.hits.append(self.path)  # type: ignore[attr-defined]
        body = b"<html><body><h1>Private</h1></body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):  # noqa: N802
        pass


def _site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    server.hits = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _task(tmp_path: Path, port: int) -> Path:
    raw = {
        "project": {"name": "credentialed-resume", "workspace": str(tmp_path / "work")},
        # 种子带凭据头：这是唯一能触发指纹漂移的形态（无头请求不参与脱敏）。
        "source": {
            "kind": "static_html",
            "seeds": [f"http://127.0.0.1:{port}/"],
            "headers": {"Authorization": SECRET},
        },
        "crawl": {"max_depth": 0, "max_pages": 5, "concurrency": 1},
        "http": {
            "allow_private_network": True, "resolve_dns": False, "respect_robots": False,
            "delay_seconds": 0, "retries": 0,
        },
        # 凭据头要真发出去，出网必须显式授权该主机。
        "egress": {"credential_domains": ["127.0.0.1"], "credential_purposes": ["fetch"]},
        "extract": {"mode": "html", "fields": {"title": {"selector": "h1", "required": True}}},
        "outputs": {"exporter": "default", "jsonl": False, "csv": False, "xlsx": False},
    }
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


def test_resume_does_not_refetch_a_completed_credentialed_seed(tmp_path: Path) -> None:
    server, thread = _site()
    try:
        path = _task(tmp_path, server.server_port)
        first = ApplicationService(path).run()
        assert first["status"] in {"succeeded", "partial_success"}
        assert server.hits == ["/"], "首轮必须真的抓到这一页"

        with StateStore(tmp_path / "work" / "state.sqlite3") as state:
            rows = state.rows("SELECT fingerprint, status, headers_json FROM frontier")
        assert len(rows) == 1, "只有种子一条 frontier 行"
        assert rows[0]["status"] == "done", "首轮结束后行必须已是终态（不是 in_progress）"
        assert "Authorization" not in rows[0]["headers_json"], "凭据头不得落盘"

        # 关键判据：resume 不得重抓。
        resumed = ApplicationService(path).run(resume=True)
        assert resumed["status"] in {"succeeded", "partial_success"}
        assert server.hits == ["/"], "resume 之后站点不得再收到请求（缺陷时这里会变成 ['/', '/']）"

        with StateStore(tmp_path / "work" / "state.sqlite3") as state:
            statuses = {row["status"] for row in state.rows("SELECT status FROM frontier")}
        assert statuses == {"done"}, "resume 之后不得有 in_progress / pending 残留"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
