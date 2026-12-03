r"""错误中心也必须与脱敏器说同一件事。

## 为什么

`quality/diagnostics.py` 有**自己一套** `_SENSITIVE_TEXT` 正则——已经是第四份实现。
它的查询参数那条写的是：

    [?&](?:access_?token|api_?key|key|password|secret)=

只认四五个写法。实测：

    error_center.json -> https://cdn.example.com/f.zip?sig=SIG_SECRET_1
    error_center.html -> 同上
    error_center.json -> https://app.example.com/api?session_id=SESS_SECRET_2

★ `sig` 是**预签名 URL** 的标准参数名（下载链接 / 图床 CDN），
而本产品是爬虫 —— **抓到的 URL 里带第三方签名是常态**。
错误中心又是要导出、要发出去的东西。

## 修法

把查询参数那一条交给 `security.redaction.is_sensitive_query_name()`
（全仓唯一真源）。本模块已依赖 `..security.paths`，不新增层次。

## 守卫（含反向断言）

- `?sig=` / `?session_id=` 的值必须被遮；
- **反向对照**：不敏感的参数（`?page=2`）必须保留；
- **反向対照**：错误中心的 JSON 与 HTML 两路都不得漏。
"""

from __future__ import annotations

import json
from pathlib import Path

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest
from omnicrawler.quality.diagnostics import redact_diagnostic_text
from omnicrawler.quality.error_center import build_error_center
from omnicrawler.state import StateStore

_SIG = "SIG_SECRET_1"
_SESS = "SESS_SECRET_2"


def test_presigned_url_signature_is_redacted() -> None:
    """★★ `?sig=` 是预签名 URL 的标准参数名 —— 必须遮。"""
    text = redact_diagnostic_text(f"https://cdn.example.com/f.zip?sig={_SIG}&sp=r")
    assert _SIG not in text, text


def test_session_id_is_redacted() -> None:
    """★ `?session_id=` 同样必须遮。"""
    text = redact_diagnostic_text(f"https://app.example.com/api?session_id={_SESS}")
    assert _SESS not in text, text


def test_harmless_query_parameters_survive() -> None:
    """★ 反向对照：`?page=2` 必须保留（否则诊断不可用）。"""
    assert "page=2" in redact_diagnostic_text("https://h/x?page=2&sort=asc")


def test_error_center_outputs_do_not_leak(tmp_path: Path) -> None:
    """★ 端到端：`error_center.json` 与 `.html` 两路都不得漏。"""
    config_path = tmp_path / "t.yaml"
    sig_url = f"https://cdn.example.com/f.zip?sig={_SIG}&sp=r"
    sess_url = f"https://app.example.com/api?session_id={_SESS}"
    config_path.write_text(
        "project: {name: t, workspace: work}\n"
        'source: {kind: static_html, seeds: ["https://example.com/"]}\n'
        'http: {user_agent: "t@example.com"}\n',
        encoding="utf-8",
    )
    config = load_config(config_path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    store = StateStore(config.workspace / "state.sqlite3")
    try:
        run_id = store.start_run("t", str(config_path))
        store.add_error(run_id, CrawlRequest(sig_url), "fetch",
                        ConnectionError(f"下载失败 {sig_url}"), True)
        store.add_error(run_id, CrawlRequest(sess_url), "fetch",
                        ConnectionError(f"调用失败 {sess_url}"), True)
        output = tmp_path / "out"
        build_error_center(store, output, run_id)
    finally:
        store.close()
    for name in ("error_center.json", "error_center.html"):
        raw = (output / name).read_bytes()
        assert _SIG.encode() not in raw, f"{name} 漏了 ?sig= 值"
        assert _SESS.encode() not in raw, f"{name} 漏了 ?session_id= 值"
    # 反向：报告不能变成空壳
    payload = json.loads((output / "error_center.json").read_text(encoding="utf-8"))
    assert payload["total_errors"] == 2, payload


def test_diagnose_from_state_does_not_leak(tmp_path: Path) -> None:
    r"""★★ `diagnose_from_state()` 的路径也得遮。

    实测：同一个模块的 `build_error_center()` 已经过 `redact_diagnostic_text`，
    **而这条路径漏了** —— `error_snippet` 里 `?sig=` / `?session_id=` 原样。
    """
    from omnicrawler.quality.diagnostics import diagnose_from_state

    config_path = tmp_path / "d.yaml"
    url = f"https://cdn.example.com/f.zip?sig={_SIG}&session_id={_SESS}"
    config_path.write_text(
        "project: {name: t, workspace: work}\n"
        'source: {kind: static_html, seeds: ["https://example.com/"]}\n'
        'http: {user_agent: "t@example.com"}\n',
        encoding="utf-8",
    )
    config = load_config(config_path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    store = StateStore(config.workspace / "state.sqlite3")
    try:
        run_id = store.start_run("t", str(config_path))
        store.add_error(run_id, CrawlRequest(url), "fetch",
                        ConnectionError(f"失败 {url}"), True)
        reports = diagnose_from_state(run_id, store)
    finally:
        store.close()
    blob = json.dumps([r.to_dict() for r in reports], ensure_ascii=False, default=str)
    assert _SIG not in blob, f"diagnose_from_state 漏了 ?sig= 值：{blob[:300]}"
    assert _SESS not in blob, f"diagnose_from_state 漏了 ?session_id= 值：{blob[:300]}"
    # 反向：分类不能因为脱敏而失效
    assert reports and reports[0].category is not None, "诊断结果不能变成空"
