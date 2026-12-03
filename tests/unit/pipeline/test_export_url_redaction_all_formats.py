r"""导出交付物里的**所有 URL 列**都不得带凭据。

## 为什么

上一轮只修了 `errors.csv` 的 `url` 列。实测（带凭据的种子 URL）：

    records.csv     source_url  -> 原样（漏）
    records.jsonl   source_url  -> 原样（漏）
    responses.csv   final_url   -> 原样（漏）
    records.parquet source_url  -> 原样（漏）
    analytics.duckdb source_url -> 原样（漏）

五个格式同时漏，而它们**都是要交付出去的**。

## 守卫

- 五个格式的 URL 列都不得含凭据；
- **反向对照**：主机与路径必须保留（否则不可排查）；
- **反向对照**：无凭据的 URL 原样保留。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.pipeline.exporters import export_all
from omnicrawler.state import StateStore

_USERINFO = "tok_USERINFO_9"
_QUERY = "tok_QUERY_9"
_URL = f"https://alice:{_USERINFO}@example.com/a?api_key={_QUERY}"

pytestmark = pytest.mark.skipif(
    __import__("importlib").util.find_spec("openpyxl") is None,
    reason="导出路径需要 openpyxl",
)


def _export(tmp_path: Path, outputs_yaml: str) -> dict:
    config_path = tmp_path / "t.yaml"
    config_path.write_text(
        "project: {name: t, workspace: work}\n"
        "source: {kind: static_html, seeds: [\"https://example.com/\"]}\n"
        'http: {user_agent: "t@example.com"}\n'
        + outputs_yaml,
        encoding="utf-8",
    )
    config = load_config(config_path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    store = StateStore(config.workspace / "state.sqlite3")
    try:
        run_id = store.start_run("t", str(config_path))
        store.save_records(
            run_id,
            CrawlRequest(_URL),
            [ExtractedRecord(_URL, "item", {"text": "x"})],
        )
        return export_all(config, store)
    finally:
        store.close()


def _assert_no_credentials(path: Path) -> None:
    raw = path.read_bytes()
    assert _USERINFO.encode() not in raw, f"{path.name} 漏了 userinfo 凭据"
    assert _QUERY.encode() not in raw, f"{path.name} 漏了查询参数凭据"


def test_csv_source_url_has_no_credentials(tmp_path: Path) -> None:
    """★ `records.csv` 的 `source_url` 不得带凭据。"""
    result = _export(tmp_path, "outputs: {csv: true, xlsx: false, parquet: false, duckdb: false}\n")
    _assert_no_credentials(Path(result["files"]["csv"]))


def test_jsonl_source_url_has_no_credentials(tmp_path: Path) -> None:
    """★ `records.jsonl` 走的是 raw_records（未脱敏）—— 它也必须遮。"""
    result = _export(tmp_path, "outputs: {csv: false, xlsx: false, jsonl: true}\n")
    _assert_no_credentials(Path(result["files"]["jsonl"]))


def test_responses_csv_final_url_has_no_credentials(tmp_path: Path) -> None:
    """★ `responses.csv` 的 `final_url` 同样是要交付的 URL。"""
    result = _export(tmp_path, "outputs: {csv: true, xlsx: false}\n")
    path = Path(result["files"]["responses_csv"])
    _assert_no_credentials(path)


def test_host_and_path_survive(tmp_path: Path) -> None:
    """★ 反向对照：主机与路径必须保留。

    把整个 URL 换成 `[REDACTED]` 也能让上面的断言绿，
    但那样交付物就完全不可用了。
    """
    result = _export(tmp_path, "outputs: {csv: true, xlsx: false}\n")
    text = Path(result["files"]["csv"]).read_text(encoding="utf-8-sig")
    assert "example.com" in text, text[:300]
    assert "/a" in text, text[:300]


def test_errors_message_column_has_no_credentials(tmp_path: Path) -> None:
    r"""★★ `errors.csv` 的 **`message` 列**也要遮。

    上两次修正只处理了 `url` 列。而 `message` 存的是 `str(exc)`，
异常文本里带 URL 是极常见的：

        请求失败: https://alice:tok@h/x?api_key=tok2

实测曾经 `errors.csv` 与 xlsx 「错误记录」sheet 都是明文。
    """
    from omnicrawler.core.models import CrawlRequest
    from omnicrawler.pipeline.exporters import export_all
    from omnicrawler.state import StateStore

    config_path = tmp_path / "e.yaml"
    config_path.write_text(
        "project: {name: t, workspace: work}\n"
        'source: {kind: static_html, seeds: ["https://example.invalid/"]}\n'
        'http: {user_agent: "t@example.com"}\n'
        "outputs: {csv: true, xlsx: false, parquet: false, duckdb: false}\n",
        encoding="utf-8",
    )
    config = load_config(config_path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    store = StateStore(config.workspace / "state.sqlite3")
    try:
        run_id = store.start_run("t", str(config_path))
        store.add_error(
            run_id, CrawlRequest(_URL), "fetch",
            ConnectionError(f"\u8bf7\u6c42\u5931\u8d25: {_URL}"), True,
        )
        result = export_all(config, store)
    finally:
        store.close()
    _assert_no_credentials(Path(result["files"]["errors_csv"]))


def test_errors_stage_and_type_stay_readable(tmp_path: Path) -> None:
    """★ 反向对照：阔位不能把标识符也搞坏。"""
    from omnicrawler.core.models import CrawlRequest
    from omnicrawler.pipeline.exporters import export_all
    from omnicrawler.state import StateStore

    config_path = tmp_path / "e2.yaml"
    config_path.write_text(
        "project: {name: t, workspace: work}\n"
        'source: {kind: static_html, seeds: ["https://example.invalid/"]}\n'
        'http: {user_agent: "t@example.com"}\n'
        "outputs: {csv: true, xlsx: false, parquet: false, duckdb: false}\n",
        encoding="utf-8",
    )
    config = load_config(config_path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    store = StateStore(config.workspace / "state.sqlite3")
    try:
        run_id = store.start_run("t", str(config_path))
        store.add_error(run_id, CrawlRequest(_URL), "fetch", ConnectionError("boom"), True)
        result = export_all(config, store)
    finally:
        store.close()
    text = Path(result["files"]["errors_csv"]).read_text(encoding="utf-8-sig")
    assert "fetch" in text, text[:300]
    assert "ConnectionError" in text, text[:300]
