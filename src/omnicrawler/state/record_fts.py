"""记录全文检索（SQLite 内置 FTS5，零新依赖）。

## 为什么单独成模块，而不是把 DDL 塞进 ``schema.SCHEMA``

``SCHEMA`` 由 ``migrations.initialize_schema`` 在**同一个事务**里逐句执行，
任何一句失败都会回滚整个迁移 —— 也就是**整个 StateStore 打不开**。
把 ``CREATE VIRTUAL TABLE ... USING fts5`` 放进去，等于把「采集能否落库」
押在「解释器的 SQLite 是否编译了 FTS5」上。

FTS5 在本仓实测可用（sqlite 3.45.3，compile_options 含 ENABLE_FTS5），但它是
**编译期选项**：某些发行版/精简构建会把它关掉。一旦缺失，本模块让
``ensure_records_fts`` 返回 False，检索入口如实报「当前 SQLite 不支持 FTS5」，
而**记录写入、导出、恢复全部照常**。

## 三条设计决定（均实测）

1. **外部内容表**（``content='records'``, ``content_rowid='rowid'``）而不是把
   ``data_json`` 再存一份。记录正文可能很大，复制一份等于把库体积翻倍；
   外部内容表只存倒排索引。代价是索引与主表**必须靠触发器保持同步**，
   且需要 ``rebuild`` 作为兜底（见 ``rebuild_records_fts``）。

2. **``tokenize='trigram'``** —— 中文没有空格，unicode61 会把一整句中文当成
   一个词，搜「价格」命中不了「商品价格表」。trigram 按 3 字符滑窗建索引，
   中英文都能子串命中。
   ★ 代价（实测）：查询短于 3 字符时**命中不到任何东西**
   （``ab`` / ``中`` / ``中文`` 全部返回空）。这是 trigram 的固有性质，不是缺陷 ——
   检索层据此把 <3 字符的查询判为「太短」并明示，而不是悄悄返回空结果。

3. **只索引 ``data_json`` / ``source_url`` / ``record_type``**，不索引
   ``evidence_json``：evidence 是字段来源与质量分（机器元数据），
   用户检索的是采集到的**内容**。

## ⚠ 触发器同步依赖 ``PRAGMA recursive_triggers=ON``

本仓 ``save_records`` 用 ``INSERT OR REPLACE``，而 **REPLACE 在
``recursive_triggers=OFF``（SQLite 默认）时不触发 AFTER DELETE** ——
实测此时旧行的倒排条目留在索引里，rowid 被新行复用后会造成**假阳性**：
搜一个已不存在的词，会命中一条根本不含它的记录。
``recursive_triggers=ON`` 时同一场景返回空集。
（普通 INSERT / DELETE / UPDATE / ``INSERT OR IGNORE`` 在两种模式下都同步正确，
只有 REPLACE 这一条路径受影响。）

因此 ``ensure_records_fts`` 不负责开这个 PRAGMA —— 它是**连接级**设置，
必须由持有连接的一方（``StateStore.__init__``）在最早的时刻打开。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..core.errors import SearchQueryError

#: 记录表的 FTS5 虚拟表名。
RECORDS_FTS_TABLE = "records_fts"

#: 与 ``records`` 主表保持同步的三条触发器名。
RECORDS_FTS_TRIGGERS: tuple[str, ...] = (
    "records_fts_ai",
    "records_fts_ad",
    "records_fts_au",
)

#: 外部内容表 + trigram 分词器的建表语句。
_CREATE_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
    data_json,
    source_url,
    record_type,
    content='records',
    content_rowid='rowid',
    tokenize='trigram'
);
"""

#: 三条同步触发器。删除与更新必须先发一条 ``'delete'`` 伪行把旧值从倒排索引
#: 里摘掉，否则旧内容会残留。全部 ``IF NOT EXISTS`` —— 重开库时不得报错。
_CREATE_TRIGGERS = (
    """
    CREATE TRIGGER IF NOT EXISTS records_fts_ai AFTER INSERT ON records BEGIN
        INSERT INTO records_fts(rowid, data_json, source_url, record_type)
        VALUES (new.rowid, new.data_json, new.source_url, new.record_type);
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS records_fts_ad AFTER DELETE ON records BEGIN
        INSERT INTO records_fts(records_fts, rowid, data_json, source_url, record_type)
        VALUES ('delete', old.rowid, old.data_json, old.source_url, old.record_type);
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS records_fts_au AFTER UPDATE ON records BEGIN
        INSERT INTO records_fts(records_fts, rowid, data_json, source_url, record_type)
        VALUES ('delete', old.rowid, old.data_json, old.source_url, old.record_type);
        INSERT INTO records_fts(rowid, data_json, source_url, record_type)
        VALUES (new.rowid, new.data_json, new.source_url, new.record_type);
    END;
    """,
)

FTS_DISABLED_MESSAGE = (
    "记录全文检索未启用；请在任务 YAML 中设置 storage.records_fts_enabled: true，"
    "再运行任务建立索引"
)


def _installed_fts_triggers(connection: sqlite3.Connection) -> tuple[str, ...]:
    return tuple(str(row[0]) for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND name IN (?, ?, ?)",
        RECORDS_FTS_TRIGGERS,
    ))


def records_fts_ready(connection: sqlite3.Connection) -> bool:
    """索引表与同步触发器齐全时，记录库允许全文检索。"""
    return records_fts_present(connection) and (
        len(_installed_fts_triggers(connection)) == len(RECORDS_FTS_TRIGGERS)
    )


def disable_records_fts(connection: sqlite3.Connection) -> None:
    """停止维护派生索引。下次开启时按记录主表重建。"""
    if not _installed_fts_triggers(connection):
        return
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        for name in RECORDS_FTS_TRIGGERS:
            connection.execute("DROP TRIGGER IF EXISTS " + name)


def fts5_available(connection: sqlite3.Connection) -> bool:
    """当前连接背后的 SQLite 是否编译了 FTS5。

    判据是 ``PRAGMA compile_options`` 里的 ``ENABLE_FTS5`` —— 不做「试着建一张表
    再回滚」那种有副作用的探测。
    """
    try:
        options = {str(row[0]) for row in connection.execute("PRAGMA compile_options")}
    except sqlite3.Error:
        return False
    return "ENABLE_FTS5" in options


def records_fts_present(connection: sqlite3.Connection) -> bool:
    """``records_fts`` 虚拟表是否已建（不建表、不抛错）。"""
    try:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name=?", (RECORDS_FTS_TABLE,)
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def ensure_records_fts(connection: sqlite3.Connection) -> bool:
    """幂等地建好 FTS5 虚拟表与同步触发器；**已有数据时补建索引**。

    旧工作区升级时 ``records`` 可能已有成千上万行，而虚拟表是新加的 ——
    只建表不补索引的话，``records_fts`` 会一直是空的（新写入的行经触发器进去，
    历史行一条都没有），用户会得到「明明有这条记录却搜不到」。
    所以首次建表后必须 ``rebuild`` 一次把存量灌进去。

    Returns:
        FTS5 是否可用且索引就绪。不可用时**不抛错**（见模块 docstring）。
    """
    if not fts5_available(connection):
        return False
    if records_fts_ready(connection):
        return True
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            if not records_fts_ready(connection):
                connection.execute(_CREATE_FTS)
                for statement in _CREATE_TRIGGERS:
                    connection.execute(statement)
                connection.execute("INSERT INTO records_fts(records_fts) VALUES('rebuild')")
    except sqlite3.Error:
        return False
    return True


def rebuild_records_fts(connection: sqlite3.Connection) -> bool:
    """从 ``records`` 主表整体重建倒排索引（修索引漂移的兜底手段）。

    Returns:
        重建是否成功。
    """
    if not records_fts_present(connection):
        return False
    try:
        connection.execute("INSERT INTO records_fts(records_fts) VALUES('rebuild')")
    except sqlite3.Error:
        return False
    return True


def fts_index_consistent(connection: sqlite3.Connection) -> bool:
    """FTS 索引与主表是否一致 —— **索引里的 rowid 集合必须恰好等于主表的 rowid 集合**。

    ## 为什么不是「``count(*)`` 相等」

    ★ 实测：外部内容表的 ``SELECT count(*) FROM records_fts`` **扫的是 content 表**
    （``EXPLAIN QUERY PLAN`` 显示 ``SCAN records_fts VIRTUAL TABLE INDEX 0:``），
    也就是说它恒等于 ``count(*) FROM records`` —— 摘掉触发器后**两者依然相等**。
    用它做判据是恒真的假守卫（第一版就是这么写的，被反向断言当场抓住）。

    FTS5 自带的 ``integrity-check`` 同样**发现不了**这类漂移（实测通过）。

    ## 真正的判据

    ``records_fts_docsize`` 是 FTS5 维护的影子表，**每条已索引文档一行**
    （``id`` 即 rowid）。它只被倒排索引的写入路径维护，不受 content 表影响：

    | 漂移形态（触发器被摘掉）          | records | docsize | 判据 |
    |-----------------------------------|---------|---------|------|
    | 基线（一切正常）                  | 2       | 2       | 一致 |
    | 删除但 AFTER DELETE 被摘          | 1       | 2       | 漂移 |
    | 插入但 AFTER INSERT 被摘          | 3       | 2       | 漂移 |
    | REPLACE 且 recursive_triggers=OFF | 2       | 3       | 漂移 |

    （以上四行均为实测值，不是推演。）

    ## 已知边界：UPDATE 漏同步检测不到

    摘掉 ``AFTER UPDATE`` 后行数不变、rowid 集合也不变 ⇒ 本判据返回 True，
    但索引里留着**旧词**（实测搜 ``alpha`` 仍命中已改成 ``omega psi`` 的行）。
    这类漂移只能靠 ``rebuild_records_fts`` 修，**行为级**由
    ``tests/unit/state/test_record_fts_consistency.py`` 的更新用例钉住。
    这里如实登记边界，而不是假装判据覆盖了全部形态。

    空库/空表时两个集合都是空，返回 True —— 判据问的是一致性，不是「非空」。
    """
    if not records_fts_present(connection):
        return False
    try:
        indexed = {
            int(row[0])
            for row in connection.execute("SELECT id FROM " + RECORDS_FTS_TABLE + "_docsize")
        }
        live = {int(row[0]) for row in connection.execute("SELECT rowid FROM records")}
    except (sqlite3.Error, TypeError, ValueError):
        return False
    return indexed == live


#: trigram 分词器按 3 字符滑窗建索引，**短于 3 字符的查询命中不到任何东西**
#: （实测 ``ab`` / ``中`` / ``中文`` 全部返回空）。这是分词器的固有性质，不是缺陷；
#: 检索层据此把过短的查询**显式拒绝**并说明原因，而不是悄悄返回空结果让
#: 用户以为「库里没有这条记录」。
FTS_MIN_QUERY_CHARS = 3

#: 单页条数上限。
FTS_MAX_LIMIT = 1000


def fts_match_expression(text: str) -> str:
    """把用户输入包成 FTS5 **短语**查询（内部双引号翻倍）。

    为什么必须包成短语而不是原样透传：FTS5 的 MATCH 语法里 ``AND`` / ``OR`` /
    ``NOT`` / ``:`` / ``*`` / ``(`` / ``)`` 都是**运算符**。原样透传时用户搜
    ``foo: bar`` 会报「no such column: foo」、搜 ``*`` 会报「unknown special
    query」—— 把一次正常检索变成一条看不懂的报错（实测）。

    包成短语后这些字符全部按字面量处理（实测 ``"foo: bar"`` / ``"*"`` /
    ``"a OR b"`` 都是合法查询且不命中无关内容）。
    """
    return '"' + text.replace('"', '""') + '"'


def search_records(
    connection: sqlite3.Connection,
    text: str,
    *,
    run_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """记录全文检索的**唯一实现**（BM25 排序 + snippet 高亮）。

    ``StateStore.search_records`` 与 GUI 的后台 worker 都调这里 —— 查询、排序、
    分页、run 过滤与输入校验**只有这一份**，避免两个调用面各写一套 SQL 后悄悄漂移。

    Args:
        connection: 已打开的连接（可以是 StateStore 的连接，也可以是只读连接）。
        text: 检索词（至少 ``FTS_MIN_QUERY_CHARS`` 个字符）。
        run_id: 只检索某次运行；None 表示全部运行。
        limit: 单页条数上限（1-``FTS_MAX_LIMIT``）。
        offset: 分页偏移。

    Returns:
        ``{"query", "run_id", "total", "limit", "offset", "engine", "results"}``。

    Raises:
        SearchQueryError: 检索词过短，或 limit / offset 越界。
        RuntimeError: 当前 SQLite 不支持 FTS5，或未启用全文检索。
    """
    if not fts5_available(connection):
        raise RuntimeError("当前 SQLite 未编译 FTS5，记录全文检索不可用")
    if not records_fts_ready(connection):
        raise RuntimeError(FTS_DISABLED_MESSAGE)
    # 输入不合法一律用 `SearchQueryError`（exit_code=2）：脚本据契约把「改输入」
    # 与「可重试的运行期失败」分开，裸 ValueError 会退 1、两类混在一起。
    needle = (text or "").strip()
    if len(needle) < FTS_MIN_QUERY_CHARS:
        raise SearchQueryError(
            f"检索词至少需要 {FTS_MIN_QUERY_CHARS} 个字符（当前 {len(needle)} 个）："
            "trigram 分词器按 3 字符滑窗建索引，更短的查询命中不到任何记录"
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= FTS_MAX_LIMIT:
        raise SearchQueryError(f"limit 必须是 1-{FTS_MAX_LIMIT} 的整数")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise SearchQueryError("offset 必须是非负整数")
    match = fts_match_expression(needle)
    # run_id 走参数化；SQL 文本里只出现固定的 `r.run_id=?`。
    filter_sql = " AND r.run_id=?" if run_id is not None else ""
    params: list[Any] = [match] + ([run_id] if run_id is not None else [])
    total = int(connection.execute(
        "SELECT COUNT(*) FROM records_fts f JOIN records r ON r.rowid=f.rowid"
        " WHERE records_fts MATCH ?" + filter_sql,
        tuple(params),
    ).fetchone()[0])
    rows = connection.execute(
        "SELECT r.record_id, r.run_id, r.source_url, r.record_type, r.data_json,"
        " bm25(records_fts) AS score,"
        " snippet(records_fts, 0, '<b>', '</b>', '...', 16) AS snippet"
        " FROM records_fts f JOIN records r ON r.rowid=f.rowid"
        " WHERE records_fts MATCH ?" + filter_sql +
        " ORDER BY score LIMIT ? OFFSET ?",
        (*params, limit, offset),
    ).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows:
        raw = row["data_json"]
        try:
            data = json.loads(raw) if isinstance(raw, str) else {}
        except (TypeError, ValueError):
            data = {}
        results.append({
            "record_id": row["record_id"],
            "run_id": row["run_id"],
            "source_url": row["source_url"],
            "record_type": row["record_type"],
            "data": data,
            "score": float(row["score"]),
            "snippet": row["snippet"],
        })
    return {
        "query": needle,
        "run_id": run_id,
        "total": total,
        "limit": limit,
        "offset": offset,
        "engine": "fts5",
        "results": results,
    }
