r"""`SECURITY_AND_COMPLIANCE.md` 对脱敏范围的声明必须含「导出交付物」。

## 为什么

文档原写：「凭据使用环境变量或 keyring；日志、诊断和 summary 脱敏」。

而实测（本轮前），导出交付物是一个**完全没脱敏的出口**：

    records.csv      source_url
    records.jsonl    source_url
    records.parquet  source_url
    analytics.duckdb source_url
    responses.csv    final_url
    errors.csv       url + message

★ 它们都是要发出去的文件 —— 比日志更需要声明。

## 守卫（含反向断言）

- 文档必须把「导出交付物的 URL 列」写进脱敏声明；
- **反向对照**：必须同时写清「用户抓到的数据字段不动」
  —— 否则下一个维护者会把脱敏扩到内容列，静默改写用户成果。
"""

from __future__ import annotations

from pathlib import Path

_DOC = Path(__file__).resolve().parents[3] / "docs" / "SECURITY_AND_COMPLIANCE.md"


def _text() -> str:
    return _DOC.read_text(encoding="utf-8")


def test_export_deliverables_are_named_in_the_redaction_scope() -> None:
    """★ 导出交付物必须被写进脱敏声明。"""
    text = _text()
    assert "导出交付物的 URL 列" in text, (
        "SECURITY_AND_COMPLIANCE.md 没把导出交付物写进脱敏范围"
    )


def test_user_extracted_content_is_explicitly_out_of_scope() -> None:
    """★ 反向对照：必须说清用户内容列**不动**，否则下一次会脱敏到内容上。"""
    text = _text()
    assert "用户**抓取到的数据字段**" in text or "**不动**" in text, (
        "文档没说明用户内容列不属于脱敏范围"
    )
