"""Probe the installed renderer against an owned local fixture, without account state."""
from __future__ import annotations

import copy
import importlib.metadata
import os
import shutil
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..core.config import AppConfig
from ..core.models import CrawlRequest


def fallback_policy(config: AppConfig) -> dict[str, Any]:
    reasons = []
    if config.section("session").get("persist_cookies"):
        reasons.append("saved_session")
    if config.section("browser").get("persist_profile"):
        reasons.append("persistent_profile")
    if config.section("source").get("auth_check"):
        reasons.append("authentication_check")
    enabled = config.section("browser").get("selenium_fallback_engine") == "playwright"
    return {"allowed": enabled and not reasons, "blocking_conditions": reasons,
            "detail": "有会话或认证要求时不自动换引擎；请使用原引擎更新登录后恢复。" if reasons else "只有显式配置的公开任务允许回退。"}


def probe(config: AppConfig) -> dict[str, Any]:
    from ..fetching.browser_fetcher import BrowserFetcher
    from ..fetching.browser_launch import resolve_browser_runtime

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b"<html><body><div id='probe'>omnicrawler-owned-renderer-probe</div></body></html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            pass

    versions = {}
    for name in ("playwright", "selenium"):
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = "missing"
    report: dict[str, Any] = {"versions": versions, "fallback": fallback_policy(config),
                              "scope": "owned_local_fixture_no_account_or_task_actions"}
    try:
        spec = resolve_browser_runtime(config)
    except ValueError:
        return {**report, "status": "unavailable", "error_type": "InvalidBrowserConfig", "duration_seconds": 0,
                "detail": "浏览器选择或启动参数无效，未启动渲染器。"}
    report.update(engine=spec.driver_kind, kernel_family=spec.engine_family)
    if spec.driver_kind == "selenium":
        firefox = spec.engine_family == "firefox"
        name, variable = (("geckodriver", "OMNICRAWL_GECKODRIVER") if firefox else
                          ("chromedriver", "OMNICRAWL_SELENIUM_DRIVER"))
        driver = os.environ.get(variable, "").strip() or shutil.which(name)
        if not driver or not Path(driver).is_file():
            return {**report, "status": "unavailable", "error_type": "LocalDriverMissing", "duration_seconds": 0,
                    "detail": f"未找到本机 {name}；请选择已安装驱动。兼容性检查不会自动下载组件。"}
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="omnicrawler-renderer-probe-") as directory:
            root = Path(directory)
            raw = copy.deepcopy(config.raw)
            raw["source"] = {"kind": "browser", "seeds": [f"http://127.0.0.1:{server.server_port}/"]}
            raw["session"] = {"persist_cookies": False}
            raw["browser"].update(actions=[], launch_args=[], headless=True, persist_profile=False, selenium_fallback_engine="")
            raw["browser"].pop("api_capture", None)
            raw["http"].update(proxy="", headers={}, delay_seconds=0, timeout_seconds=5, selenium_watchdog_seconds=10,
                               allow_private_network=True, respect_robots=False)
            raw["egress"].update(enabled=True, allowed_domains=["127.0.0.1"], credential_domains=[], audit=True)
            raw["crawl"]["allow_domains"] = ["127.0.0.1"]
            raw["project"]["workspace"] = str(root)
            raw["project"]["root"] = str(root)
            raw["ai"] = {"mode": "disabled", "providers": {}}
            raw["storage"] = {}
            isolated = AppConfig(root / "probe.yaml", root, raw, root)
            fetcher = BrowserFetcher(isolated)
            try:
                result = fetcher.fetch(CrawlRequest(raw["source"]["seeds"][0], render=True))
                if b"omnicrawler-owned-renderer-probe" not in result.body:
                    raise ValueError("Renderer probe content did not match")
                report.update(status="passed", actual_engine=spec.driver_kind, actual_kernel_family=spec.engine_family, detail="本机引擎完成了受控页面渲染与出口拦截；真实站点仍需试跑。")
            finally:
                values = getattr(fetcher, "runtime_versions", {})
                if isinstance(values, dict):
                    report["runtime_versions"] = {
                        key: value for key, value in values.items()
                        if key in {"browser", "driver"} and isinstance(value, str)
                        and len(value) <= 64 and value.replace(".", "").isdigit()
                    }
                fetcher.close()
    except Exception as exc:
        detail = "引擎探测未通过。检查浏览器和驱动组合；有会话的任务请先修复原引擎，再重新登录。"
        if type(exc).__name__ == "SeleniumRuntimeUnavailableError":
            detail = "浏览器已启动，但强制 BiDi 拦截未完成；检查报告中的浏览器和驱动版本，或显式选择 Playwright 后重新登录。未关闭出口拦截。"
        elif type(exc).__name__ == "SessionNotCreatedException":
            detail = "浏览器会话创建失败；先核对本机浏览器与驱动版本是否匹配，再检查配置的会话目录是否被占用。"
        report.update(status="unavailable", error_type=type(exc).__name__, detail=detail)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    report["duration_seconds"] = round(time.monotonic() - started, 3)
    return report
