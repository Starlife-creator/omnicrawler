"""导出交付物里不得出现 URL 内嵌凭据。

## 为什么

用一个带凭据的种子 URL 跑一次任务，然后扫所有产出文件：

    seeds: ["https://alice:tok_CSV123@127.0.0.1:1/x"]

实测结果：

    clean: records.csv / responses.csv / summary.json / quality_report.json / …
    LEAK:  errors.csv

而 `errors.csv` 里的那一行长这样：

    https://alice:tok_CSV123@127.0.0.1:1/x,policy,PermissionError,...

★ 导出交付物是要**发出去 / 归档 / 交给别人**的东西。
同一份输出里其他文件都已经脱敏了，只有这一张漏了 ——
又一处「同一形状，改了几份」。

## 修法

写表前对 `url` 列过 `security.redaction.redact_url`（与日志路径同一个函数，
语义一致：保留用户名、只遮口令）。不另写一份正则。

## 守卫

- `errors.csv` 的 `url` 列不得含口令；
- **反向对照**：不带凭据的 URL 必须原样保留（不能把正常 URL 也遮了）；
- **反向对照**：行数与其他列不能变（脱敏不能吃掉记录）。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from omnicrawler.security.redaction import redact_url

_REPO = Path(__file__).resolve().parents[3]
_EXPORTERS = _REPO / "src" / "omnicrawler" / "pipeline" / "exporters.py"

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("ruamel") is None or importlib.util.find_spec("openpyxl") is None,
    reason="导出路径需要 ruamel.yaml 与 openpyxl",
)


def test_redact_url_keeps_username_and_masks_password() -> None:
    """语义锚点：只遮口令，不连用户名一起丢。"""
    assert redact_url("https://alice:tok_CSV123@h/p") == "https://alice:<redacted>@h/p"


def test_exporters_redacts_the_errors_url_column() -> None:
    """★ 装配守卫：源码里必须在写 `errors.csv` 之前对 url 脱敏。

    不去真跑一次完整任务（需要浏览器/网络，且那是另一类判据），
    而是钉住「写表前过了 redact_url」这一个事实。
    """
    source = _EXPORTERS.read_text(encoding="utf-8")
    # ★ 2026-12-03：改用 `redact_log_text` —— 它同时遮挡 userinfo 与**查询参数**里的凭据，
    #   而 `redact_url` 只看 userinfo（实测：`?api_key=tok` 原样导出）。
    #
    # ★★ 2026-12-03（第三次）：本来锤的是 `"url": redact_log_text(` 这个**字面形状**。
    #   后来发现 `message` 列也会漏（异常文本里带 URL），于是改成对**整行所有
    #   字符串值**遍历脱敏 —— 字面形状变了，但守卫要守的事情没变。
    #
    #   所以改成锤**行为**：`error_rows` 的列举里必须出现 `redact_log_text(`，
    #   且它在 errors.csv 写之前。
    assert "redact_log_text" in source, "exporters.py 里没有引入 redact_log_text"
    redact_at = source.find("redact_log_text(value)")
    assert redact_at >= 0, "没有对 error_rows 的值做脱敏"
    write_at = source.find('error_path = output / "errors.csv"')
    assert write_at > redact_at, "脱敏写在了写表之后 —— 等于没脱"


def test_redaction_does_not_drop_rows() -> None:
    """★ 反向对照：脱敏只改一个字段，不能把行数或其他列搞没。"""
    rows = [
        {"url": "https://u:pw@h/1", "stage": "policy", "error_type": "X", "message": "m"},
        {"url": "https://plain.example/2", "stage": "fetch", "error_type": "Y", "message": "n"},
    ]
    redacted = [{**row, "url": redact_url(str(row.get("url") or ""))} for row in rows]

    assert len(redacted) == len(rows)
    assert "pw" not in redacted[0]["url"]
    # 不带凭据的原样保留。
    assert redacted[1]["url"] == "https://plain.example/2"
    # 其他列不变。
    assert [r["stage"] for r in redacted] == ["policy", "fetch"]
    assert [r["message"] for r in redacted] == ["m", "n"]


def test_errors_csv_masks_query_parameter_secrets() -> None:
    r"""★★ 查询参数里的凭据也必须遮 —— 实测曾经原样导出。

    上一轮只挡了 `user:pass@host`（用 `redact_url`）。而用户把密钥写在
    查询字符串里也很常见（`?api_key=` / `?token=`）。实测：

        seeds: ["https://example.invalid/x?api_key=tok_EC_88"]
        errors.csv -> …,https://example.invalid/x?api_key=tok_EC_88,…   ← 原样

    而 `redact_log_text` 两种都处理。导出交付物是要发出去的，必须用严格的那个。
    """
    from omnicrawler.security.redaction import redact_log_text

    url = "https://example.invalid/x?api_key=tok_EC_88&page=2"
    assert "tok_EC_88" not in redact_log_text(url)
    # ★ 反向对照：无密钥的参数必须保留（否则完全不可排查）
    assert "page=2" in redact_log_text(url)


def test_exporters_use_the_strict_redactor_for_the_error_rows() -> None:
    """★装配守卫：导出端必须用 `redact_log_text`，不能用只管 userinfo 的 `redact_url`。

    ★ 这条不能只看「字面量在不在」—— 真正要守的是「写入 errors.csv 之前，
整行的字符串值都过了严格脱敏」。两者要分开写。
    """
    source = _EXPORTERS.read_text(encoding="utf-8")
    assert "redact_log_text(value)" in source, (
        "errors.csv 的值没用严格脱敏 —— 查询参数里的凭据会原样导出"
    )
    # ★ 反向对照：不得只脱敏 `url` 一个列（`message` 列就是这么漏的）
    assert '"url": redact_log_text(' not in source, (
        "只给 url 列脱敏 —— message 列会明文带凭据"
    )
