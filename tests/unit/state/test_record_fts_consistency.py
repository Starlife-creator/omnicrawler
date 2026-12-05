"""FTS5 索引与 `records` 主表的一致性守卫（B4-1）。

## 为什么需要这个文件

`records_fts` 是**外部内容表**（`content='records'`）：倒排索引里**不存正文**，
只存「rowid → 哪些 trigram 出现过」。正文仍在 `records` 里。

这意味着索引与主表的一致性**完全靠三条触发器维持**，没有任何数据库层面的
约束兜底。一旦触发器被摘掉（或某条 DML 路径绕过了它们），
用户会遇到两种错误，而**两种都不会报错**：

1. **漏命中**：记录明明在库里，搜不到；
2. **假阳性**：搜一个已不存在的词，命中一条根本不含它的记录 ——
   更危险，因为用户会相信这个结果。

本文件用**行为断言**（插入 / 更新 / 删除后检索结果必须同步）钉住这两点，
并额外钉住 `save_records` 实际走的 `INSERT OR REPLACE` 路径 ——
它在 SQLite 默认的 `recursive_triggers=OFF` 下**不触发 AFTER DELETE**，
是本仓唯一会绕过同步的写入形态。

## 判据口径

* 一致性用**检索结果**判断（用户真正依赖的东西），不是「表存在」；
* 假阳性用 **JOIN 回主表**判断 —— 只查 FTS 命中 rowid 不足以发现
  「rowid 被复用、索引里残留旧词」这种形态；
* `fts_index_consistent` 的行数相等判据**单独**跑一遍：触发器被摘掉时
  它必须变红（见 `test_consistency_check_detects_dropped_triggers`）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from omnicrawler.core.errors import SearchQueryError
from omnicrawler.state.record_fts import (
    FTS_MIN_QUERY_CHARS,
    RECORDS_FTS_TRIGGERS,
    fts_index_consistent,
    records_fts_present,
)
from omnicrawler.state.state_store import StateStore


def _store(tmp_path: Path) -> StateStore:
    return StateStore(tmp_path / "state.sqlite3", records_fts_enabled=True)


def _add_run(store: StateStore, run_id: str = "run1") -> None:
    store.conn.execute(
        "INSERT INTO runs VALUES(?,?,?,?,?,?,?)",
        (run_id, "proj", "c.yaml", "t0", None, "running", None),
    )


def _insert(store: StateStore, record_id: str, data_json: str,
            *, run_id: str = "run1", sql: str = "INSERT") -> None:
    store.conn.execute(
        f"{sql} INTO records VALUES(?,?,?,?,?,?,?,?)",
        (record_id, run_id, "fp", f"http://x/{record_id}", "item",
         data_json, "{}", "t0"),
    )


def _hit_ids(store: StateStore, needle: str, *, run_id: str | None = None) -> list[str]:
    """经 FTS 命中并 **JOIN 回主表**取 record_id —— 这样残留索引也能暴露。"""
    where = "records_fts MATCH ?"
    params: list[object] = ['"' + needle.replace('"', '""') + '"']
    if run_id is not None:
        where += " AND r.run_id=?"
        params.append(run_id)
    rows = store.conn.execute(
        "SELECT r.record_id FROM records_fts f JOIN records r ON r.rowid=f.rowid"
        f" WHERE {where} ORDER BY r.record_id",
        tuple(params),
    ).fetchall()
    return [str(row[0]) for row in rows]


# ---------------------------------------------------------------- 装配


def test_probe_is_not_vacuous(tmp_path: Path) -> None:
    """先确认探测非空 —— 否则下面所有断言都是「空集对空集」的假通过。"""
    store = _store(tmp_path)
    try:
        assert store.fts_enabled, "FTS5 不可用：本文件全部判据都会恒真，必须显式失败"
        assert records_fts_present(store.conn)
        triggers = {
            str(row[0]) for row in store.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            )
        }
        assert set(RECORDS_FTS_TRIGGERS) <= triggers, (
            f"同步触发器缺失：{sorted(set(RECORDS_FTS_TRIGGERS) - triggers)}"
        )
        assert len(RECORDS_FTS_TRIGGERS) == 3
    finally:
        store.close()


def test_recursive_triggers_is_on(tmp_path: Path) -> None:
    """StateStore 必须打开 recursive_triggers —— REPLACE 同步的前提。"""
    store = _store(tmp_path)
    try:
        assert int(store.conn.execute("PRAGMA recursive_triggers").fetchone()[0]) == 1
    finally:
        store.close()


# ---------------------------------------------------------------- 同步


def test_insert_is_searchable(tmp_path: Path) -> None:
    """插入后立刻可检索（AFTER INSERT 触发器）。"""
    store = _store(tmp_path)
    try:
        _add_run(store)
        _insert(store, "r1", '{"t":"alpha beta gamma"}')
        store.conn.commit()
        assert _hit_ids(store, "alpha") == ["r1"]
    finally:
        store.close()


def test_update_removes_old_term_and_adds_new(tmp_path: Path) -> None:
    """更新后旧词必须消失、新词必须命中（AFTER UPDATE 先 delete 后 insert）。"""
    store = _store(tmp_path)
    try:
        _add_run(store)
        _insert(store, "r1", '{"t":"alpha beta gamma"}')
        store.conn.commit()
        assert _hit_ids(store, "alpha") == ["r1"]
        store.conn.execute("UPDATE records SET data_json=? WHERE record_id=?",
                           ('{"t":"delta epsilon"}', "r1"))
        store.conn.commit()
        assert _hit_ids(store, "alpha") == [], "旧词残留 —— 索引与主表已不一致"
        assert _hit_ids(store, "delta") == ["r1"]
    finally:
        store.close()


def test_delete_removes_from_index(tmp_path: Path) -> None:
    """删除后检索不到（AFTER DELETE 触发器）。"""
    store = _store(tmp_path)
    try:
        _add_run(store)
        _insert(store, "r1", '{"t":"alpha beta gamma"}')
        store.conn.commit()
        assert _hit_ids(store, "alpha") == ["r1"]
        store.conn.execute("DELETE FROM records WHERE record_id=?", ("r1",))
        store.conn.commit()
        assert _hit_ids(store, "alpha") == []
    finally:
        store.close()


def test_insert_or_replace_does_not_leave_stale_terms(tmp_path: Path) -> None:
    """★ `INSERT OR REPLACE` 后旧词必须消失 —— `save_records` 的实际写入形态。

    这是本仓唯一会绕过 AFTER DELETE 的路径（REPLACE 在 recursive_triggers=OFF
    时不触发删除触发器）。若 rowid 被后续行复用，残留索引会变成**假阳性**：
    搜一个已不存在的词，命中一条根本不含它的记录。
    """
    store = _store(tmp_path)
    try:
        _add_run(store)
        _insert(store, "r1", '{"t":"alpha beta gamma"}')
        store.conn.commit()
        assert _hit_ids(store, "alpha") == ["r1"]
        _insert(store, "r1", '{"t":"delta epsilon"}', sql="INSERT OR REPLACE")
        store.conn.commit()
        assert _hit_ids(store, "alpha") == [], (
            "REPLACE 后旧词仍命中 —— 检索会返回不含该词的记录（假阳性）"
        )
        assert _hit_ids(store, "delta") == ["r1"]
        # 再删掉并插入一条新记录，确认被释放的 rowid 不会带着旧词复活。
        store.conn.execute("DELETE FROM records WHERE record_id=?", ("r1",))
        _insert(store, "r2", '{"t":"zeta eta theta"}')
        store.conn.commit()
        assert _hit_ids(store, "delta") == [], "rowid 复用后旧词复活 —— 假阳性"
        assert _hit_ids(store, "alpha") == []
    finally:
        store.close()


def test_insert_or_ignore_does_not_index_ignored_row(tmp_path: Path) -> None:
    """`INSERT OR IGNORE` 被忽略时不得把被忽略的内容写进索引。"""
    store = _store(tmp_path)
    try:
        _add_run(store)
        _insert(store, "r1", '{"t":"alpha beta gamma"}')
        store.conn.commit()
        _insert(store, "r1", '{"t":"ignoredcontent"}', sql="INSERT OR IGNORE")
        store.conn.commit()
        assert _hit_ids(store, "alpha") == ["r1"]
        assert _hit_ids(store, "ignoredcontent") == [], (
            "被 IGNORE 的行内容进了索引 —— 检索会命中库里不存在的内容"
        )
    finally:
        store.close()


# ---------------------------------------------------------------- 判据本身


def test_consistency_check_detects_dropped_triggers(tmp_path: Path) -> None:
    """★ `fts_index_consistent` 必须在触发器被摘掉后**变红**。

    这是判据的反向验证：摘掉 AFTER DELETE 后再删一行，索引会多出一条；
    行数相等判据必须返回 False。
    """
    store = _store(tmp_path)
    try:
        _add_run(store)
        _insert(store, "r1", '{"t":"alpha beta gamma"}')
        _insert(store, "r2", '{"t":"delta epsilon"}')
        store.conn.commit()
        assert fts_index_consistent(store.conn) is True

        store.conn.execute("DROP TRIGGER records_fts_ad")
        store.conn.execute("DELETE FROM records WHERE record_id=?", ("r2",))
        store.conn.commit()
        assert fts_index_consistent(store.conn) is False, (
            "删行后索引仍多一条，判据却报一致 —— 这条判据没有真正守住一致性"
        )
    finally:
        store.close()


def test_consistency_check_is_true_for_empty_database(tmp_path: Path) -> None:
    """空库两者都是 0 ⇒ 一致。判据问的是一致性，不是「非空」。"""
    store = _store(tmp_path)
    try:
        assert fts_index_consistent(store.conn) is True
    finally:
        store.close()


# ---------------------------------------------------------------- 旧库升级


def test_legacy_database_gets_backfilled_index(tmp_path: Path) -> None:
    """★ 旧工作区（已有记录、无 FTS 表）升级后，**存量必须可检索**。

    只建表不 rebuild 的话，索引里只有升级之后新写入的行 ——
    用户会得到「明明有这条记录却搜不到」。
    """
    path = tmp_path / "legacy.sqlite3"
    legacy = sqlite3.connect(path)
    try:
        legacy.executescript(
            """
            CREATE TABLE runs(run_id TEXT PRIMARY KEY, project_name TEXT NOT NULL,
              config_path TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
              status TEXT NOT NULL, summary_json TEXT);
            CREATE TABLE records(record_id TEXT PRIMARY KEY,
              run_id TEXT NOT NULL REFERENCES runs(run_id),
              request_fingerprint TEXT NOT NULL, source_url TEXT NOT NULL,
              record_type TEXT NOT NULL, data_json TEXT NOT NULL,
              evidence_json TEXT NOT NULL, created_at TEXT NOT NULL);
            INSERT INTO runs VALUES('run1','proj','c.yaml','t0',NULL,'running',NULL);
            """
        )
        for index in range(5):
            legacy.execute(
                "INSERT INTO records VALUES(?,?,?,?,?,?,?,?)",
                (f"r{index}", "run1", "fp", f"http://x/{index}", "item",
                 f'{{"t":"legacyrow {index}"}}', "{}", "t0"),
            )
        legacy.commit()
        assert not records_fts_present(legacy), "夹具前提：旧库不该有 FTS 表"
    finally:
        legacy.close()

    store = StateStore(path, records_fts_enabled=True)
    try:
        assert store.fts_enabled
        assert fts_index_consistent(store.conn) is True
        assert len(_hit_ids(store, "legacyrow")) == 5, (
            "存量记录未进索引 —— 升级后历史数据全部搜不到"
        )
    finally:
        store.close()

# ---------------------------------------------------------------- 输入校验


@pytest.mark.parametrize("needle", ["", "  ", "ab", "\u4ef7\u683c", "a"])
def test_short_query_is_rejected_with_a_reason(tmp_path: Path, needle: str) -> None:
    """★ 短于 3 字符的查询必须**显式拒绝**并说明原因。

    trigram 分词器对 <3 字符的查询命中不到任何东西。若不拒绝，用户会得到
    「库里没有这条记录」的错误结论 —— 而真相是查询太短、根本没查。
    """
    store = _store(tmp_path)
    try:
        _add_run(store)
        _insert(store, "r1", '{"t":"alpha beta gamma"}')
        store.conn.commit()
        with pytest.raises(SearchQueryError) as excinfo:
            store.search_records(needle)
        assert str(FTS_MIN_QUERY_CHARS) in str(excinfo.value)
        assert str(excinfo.value).strip(), "拒绝时必须给出原因，不能是空消息"
    finally:
        store.close()


@pytest.mark.parametrize("limit,offset", [(0, 0), (1001, 0), (True, 0), (50, -1), (50, True)])
def test_paging_arguments_are_validated(tmp_path: Path, limit: int, offset: int) -> None:
    store = _store(tmp_path)
    try:
        _add_run(store)
        _insert(store, "r1", '{"t":"alpha beta gamma"}')
        store.conn.commit()
        with pytest.raises(SearchQueryError):
            store.search_records("alpha", limit=limit, offset=offset)
    finally:
        store.close()


# ★ 每一项都**≥3 字符**：否则会先被「检索词过短」判据拒掉，
# 根本走不到 MATCH 语法那一步（第一版把 "*" 放进来，就是这样落进长度分支）。
@pytest.mark.parametrize(
    "needle",
    [
        "foo: bar",
        "a OR b",
        "NOT x",
        "(paren)",
        'has"quote',
        "a AND b",
        "col:val",
        "pre*fix",
        "NEAR(x y)",
    ],
)
def test_fts_operators_in_user_input_are_neutralised(tmp_path: Path, needle: str) -> None:
    """★ 用户输入里的 FTS5 运算符必须按**字面量**处理，不能变成语法错误。

    原样透传给 MATCH 时：``foo: bar`` 报「no such column: foo」、``*`` 报
    「unknown special query」—— 把一次正常检索变成一条看不懂的报错（实测）。
    包成短语后这些都必须是**合法查询**，且不命中无关内容。
    """
    store = _store(tmp_path)
    try:
        _add_run(store)
        _insert(store, "r1", '{"t":"alpha beta gamma"}')
        store.conn.commit()
        # 关键：必须**不抛错**。原样透传时这里会抛 sqlite3.OperationalError。
        result = store.search_records(needle)
        assert result["engine"] == "fts5"
        assert result["results"] == [], (
            f"{needle!r} 被当成运算符后命中了无关记录")
    finally:
        store.close()


def test_operator_input_never_raises_sqlite_error(tmp_path: Path) -> None:
    """正常输入（含运算符字符）永不抛 SQLite 语法错 —— 契约单独钉一遍。"""
    store = _store(tmp_path)
    try:
        _add_run(store)
        _insert(store, "r1", '{"t":"alpha beta gamma"}')
        store.conn.commit()
        for needle in ("foo: bar", "a OR b", "col:val", "pre*fix"):
            try:
                store.search_records(needle)
            except sqlite3.Error as exc:  # pragma: no cover - 缺口存在时才会走到
                pytest.fail(f"{needle!r} 触发了 SQLite 语法错：{exc}")
    finally:
        store.close()


def test_new_workspace_leaves_search_disabled_by_default(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as store:
        assert not store.fts_enabled
        assert not records_fts_present(store.conn)
        with pytest.raises(RuntimeError, match="storage.records_fts_enabled"):
            store.search_records("alpha")


def test_switching_off_stops_index_updates_until_reenabled(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    with StateStore(path, records_fts_enabled=True) as store:
        _add_run(store)
        _insert(store, "r1", '{"t":"alpha"}')
        store.conn.commit()
        assert _hit_ids(store, "alpha") == ["r1"]

    with StateStore(path) as store:
        assert _hit_ids(store, "alpha") == ["r1"]

    with StateStore(path, records_fts_enabled=False) as store:
        _insert(store, "r1", '{"t":"omega"}', sql="INSERT OR REPLACE")
        store.conn.commit()
        with pytest.raises(RuntimeError, match="storage.records_fts_enabled"):
            store.search_records("omega")

    with StateStore(path, records_fts_enabled=True) as store:
        assert _hit_ids(store, "alpha") == []
        assert _hit_ids(store, "omega") == ["r1"]


def test_reopen_is_idempotent(tmp_path: Path) -> None:
    """重开库后索引仍在且仍一致（建表语句全部 IF NOT EXISTS）。"""
    path = tmp_path / "state.sqlite3"
    first = StateStore(path, records_fts_enabled=True)
    try:
        _add_run(first)
        _insert(first, "r1", '{"t":"alpha beta gamma"}')
        first.conn.commit()
    finally:
        first.close()
    second = StateStore(path, records_fts_enabled=True)
    try:
        assert second.fts_enabled
        assert records_fts_present(second.conn)
        assert fts_index_consistent(second.conn) is True
        assert _hit_ids(second, "alpha") == ["r1"]
        triggers = {
            str(row[0]) for row in second.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            )
        }
        assert set(RECORDS_FTS_TRIGGERS) <= triggers
    finally:
        second.close()
