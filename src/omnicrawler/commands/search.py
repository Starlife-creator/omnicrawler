"""记录全文检索命令（B4-1）。

把 ``StateStore.search_records`` 暴露给 CLI。**不在这里另立一套检索语义** ——
排序（BM25）、分页、run 过滤与短语引用规则全部由 ``search_records`` 一处决定，
本模块只负责：解析配置 → 定位状态库 → 传参 → 把结果原样交给调用方。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.config import load_config
from ..state import StateStore
from ..state.record_fts import FTS_DISABLED_MESSAGE


def execute(
    config: str,
    text: str,
    *,
    run_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """在任务工作区的记录库里做全文检索。

    Args:
        config: 任务配置文件路径（YAML）—— 用来定位工作区。
        text: 检索词（至少 3 个字符，见 ``RecordsMixin._FTS_MIN_QUERY_CHARS``）。
        run_id: 只检索某次运行；None 表示全部。
        limit: 单页条数上限。
        offset: 分页偏移。

    Returns:
        ``search_records`` 的返回值，外加 ``workspace`` / ``database`` 两个定位字段。

    Raises:
        FileNotFoundError: 状态库不存在（任务还没跑过）。
        RuntimeError: 配置未启用索引，或当前 SQLite 不支持 FTS5。
        ValueError: 检索词过短，或 limit / offset 越界。
    """
    loaded = load_config(config)
    if loaded.section("storage").get("records_fts_enabled") is not True:
        raise RuntimeError(FTS_DISABLED_MESSAGE)
    database = Path(loaded.workspace) / "state.sqlite3"
    if not database.is_file():
        raise FileNotFoundError(
            f"断点数据库不存在: {database}。"
            "请先运行采集任务（omnicrawler run -c <配置>）再检索。"
        )
    with StateStore(database, records_fts_enabled=True) as state:
        result = state.search_records(text, run_id=run_id, limit=limit, offset=offset)
    return {**result, "workspace": str(loaded.workspace), "database": str(database)}
