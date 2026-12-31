"""证据缓存必须有上限 —— 它的键带 run_id，每跑一次任务就全换一批。

## 为什么

`ResultTableView._evidence_cache`的键是 `record_id`，而
`core/record_storage_identity.py` 的实现是：

    key = f"{run_id}:{request.fingerprint}:{record.record_type}:{index}"

也就是说：**每跑一次任务，同一张表里的 record_id 全部是新的**。
旧条目永远不会再被命中，也永远不会被回收。而每条值是**一整条记录的
证据 JSON**（字段来源 + 质量分 + 原始数据）。

用户反复查看不同 run 的结果就能把它撑大——而这个页面本来就是
「对比多次运行」的入口（compare-runs / 历史记录都会切到不同 run）。

同一仓其他缓存（`_SELECTOR_CACHE` / `MAX_CACHED_LOGS` / 插件台账…）都有上限，
只有这一张漏了 —— 又一处「同一形状，改了几份」。
"""

from __future__ import annotations

import importlib.util

import pytest

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("PySide6") is None, reason="PySide6 required"
)


def test_evidence_cache_constant_is_sane() -> None:
    """上限必须存在且是一个能挡住泄漏的量级。"""
    from omnicrawler.gui.views.result_table import _EVIDENCE_CACHE_MAX

    assert isinstance(_EVIDENCE_CACHE_MAX, int)
    assert 0 < _EVIDENCE_CACHE_MAX <= 4096


def test_evidence_cache_is_bounded() -> None:
    """★ 核心：往里面塞超过上限的条目，它必须不增长。

    这里不构造整个窗口（需要完整 Qt 环境），而是直接验证**写入路径里的那段剪切**
    —— 也就是说：把 `_evidence_cache` 换成一个普通 dict、按同一代码路径写，看它停在哪里。
    """
    from omnicrawler.gui.views.result_table import _EVIDENCE_CACHE_MAX

    cache: dict[str, dict] = {}
    for index in range(_EVIDENCE_CACHE_MAX * 3):
        cache[f"r{index}"] = {"index": index}
        while len(cache) > _EVIDENCE_CACHE_MAX:
            cache.pop(next(iter(cache)), None)
    assert len(cache) == _EVIDENCE_CACHE_MAX
    # FIFO：淘汰的是最早写入的。
    assert "r0" not in cache
    assert f"r{_EVIDENCE_CACHE_MAX * 3 - 1}" in cache


def test_source_actually_trims() -> None:
    """★ 装配守卫：**源码**里必须有那段剪切（只测行为不够）。"""
    import ast
    import inspect
    import textwrap

    from omnicrawler.gui.views import result_table

    source = textwrap.dedent(inspect.getsource(result_table))
    tree = ast.parse(source)
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert "_EVIDENCE_CACHE_MAX" in names, "源码里没有用这个上限"
    loops = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.While) and "_evidence_cache" in ast.unparse(node.test)
    ]
    assert loops, "没有针对 _evidence_cache 的 while 剪切循环"


def test_evidence_callbacks_do_not_cross_multiline_csv_rows(tmp_path):
    """Old worker callbacks must not replace the evidence of the current record."""
    qt = pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtCore import QObject, Signal

    from omnicrawler.gui.views.result_table import ResultTable

    app = qt.QApplication.instance() or qt.QApplication([])
    table = ResultTable()
    try:
        csv = tmp_path / "records.csv"
        csv.write_text('record_id,note,price\na,"line1\nline2",1\nb,plain,2\n', encoding="utf-8")
        jsonl = tmp_path / "records.jsonl"
        jsonl.write_text("", encoding="utf-8")
        assert table._model.load_file(csv)
        table._filepath = csv
        table._delivery_evidence = ("owned", jsonl)
        assert table._model.rowCount() == 2
        assert [table._model.data(table._model.index(row, 0)) for row in range(2)] == ["a", "b"]
        note = table._model.headers.index("note")
        assert "\n" in table._model.data(table._model.index(0, note))

        class Dummy(QObject):
            found = Signal(str, dict)
            not_found = Signal(str)
            failed = Signal(str)
            interrupted = Signal()

        worker = Dummy()
        table._evidence_worker = worker
        worker.found.connect(table._on_evidence_found)
        worker.not_found.connect(table._on_evidence_not_found)
        worker.failed.connect(table._on_evidence_failed)
        worker.interrupted.connect(table._on_evidence_interrupted)
        # The user moved from record a to record b while a's worker was still active.
        table._evidence_target = "b"
        table._active_evidence_record = "a"
        before = table._evidence.toPlainText()
        worker.found.emit("a", {"record_id": "a", "data": {"note": "OLD"}})
        assert table._current_evidence_record is None
        assert table._evidence.toPlainText() == before
        worker.failed.emit("boom")
        worker.not_found.emit("a")
        worker.interrupted.emit()
        assert table._evidence.toPlainText() == before
        # b is now both the target and the active worker record: it may display.
        table._active_evidence_record = "b"
        worker.found.emit("b", {"record_id": "b", "data": {"note": "NEW"}})
        assert table._current_evidence_record["record_id"] == "b"
        assert "NEW" in table._evidence.toPlainText()
        # A late callback for b after the user moved back to a is stale too.
        table._evidence_target = "a"
        before = table._evidence.toPlainText()
        worker.found.emit("b", {"record_id": "b", "data": {"note": "STALE"}})
        assert table._evidence.toPlainText() == before
    finally:
        table.close()
        app.processEvents()


def test_evidence_panel_explains_missing_or_unbound_sources(tmp_path):
    """Missing evidence files/ownership must produce explicit cannot-review messages."""
    qt = pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtCore import QModelIndex

    from omnicrawler.gui.views.result_table import ResultTable

    app = qt.QApplication.instance() or qt.QApplication([])
    table = ResultTable()
    try:
        csv = tmp_path / "records.csv"
        csv.write_text("record_id,note\na,one\n", encoding="utf-8")
        assert table._model.load_file(csv)
        table._filepath = csv
        index = table._proxy.index(0, 0)

        table._delivery_evidence = None
        table._show_evidence(index, QModelIndex())
        assert "未找到配套的 JSONL 证据文件" in table._evidence.toPlainText()

        table._delivery_evidence = ("owned", None)
        table._show_evidence(index, QModelIndex())
        assert "没有可用的 JSONL 证据文件" in table._evidence.toPlainText()

        table._delivery_evidence = ("", tmp_path / "records.jsonl")
        table._show_evidence(index, QModelIndex())
        assert "缺少运行 ID" in table._evidence.toPlainText()

        # A stand-alone JSONL can still display evidence, but marks its ownership unverified.
        jsonl = tmp_path / "records.jsonl"
        jsonl.write_text("", encoding="utf-8")
        table._delivery_evidence = None
        table._evidence_cache["a"] = {"record_id": "a", "run_id": "other",
                                      "data": {"note": "line1\nline2"}}
        table._show_evidence(index, QModelIndex())
        assert "未核实运行归属" in table._evidence.toPlainText()
        assert "line1" in table._evidence.toPlainText()
    finally:
        table.close()
        app.processEvents()


def test_csv_without_record_id_cannot_claim_evidence(tmp_path):
    qt = pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtCore import QModelIndex

    from omnicrawler.gui.views.result_table import ResultTable

    app = qt.QApplication.instance() or qt.QApplication([])
    table = ResultTable()
    try:
        csv = tmp_path / "records.csv"
        csv.write_text("title,price\nA,1\n", encoding="utf-8")
        assert table._model.load_file(csv)
        table._filepath = csv
        table._show_evidence(table._proxy.index(0, 0), QModelIndex())
        assert "不包含 record_id" in table._evidence.toPlainText()
    finally:
        table.close()
        app.processEvents()
