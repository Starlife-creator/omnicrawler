"""主交付出口的截断必须**计数并告诉用户**。

## 为什么

`services/table_io` 的 CSV 与 XLSX 写入器都会数被截断的单元格，
并在 `warnings` 里写明「CSV 有 N 个单元格超过应用字符上限（...），内容已截断」。

而 `pipeline/exporters.py` —— **主交付出口**（records.csv / responses.csv / errors.csv /
record_quality.csv）—— 用的是同一个 `excel_safe`，**不计数、不警告**。

实测：40000 字符的值导出后变成 32700，而 summary 里一个字都没说。
那是「拿到一份被静默截断的数据」。

## 修法

- 新增 `_MAX_CELL_CHARS = 32700`（与 `table_io` 同一个限）；
- `_write_rows()` 返回被截断的单元格数（本来返回 `None`）；
- records.csv 的写入循环同样计数；
- 四个 CSV 加总进 `summary.warnings`，并指出**完整内容在哪里**（records.jsonl / 断点库）。

★ 指向完整内容很重要：只说「被截断了」而不告诉去哪取完整值，
用户仍然只能重跑一遍。

## 守卫（含反向断言）

- `_write_rows` 对超长值返回正确计数；
- **反向对照**：不超长时返回 0（不能恒为正）；
- **反向对照**：截断后的内容长度不超过上限（修了计数不能把截断本身弄坏）；
- 警告文案必须包含上限值与取完整值的去处。
"""

from __future__ import annotations

import io

from omnicrawler.pipeline.exporters import _MAX_CELL_CHARS, _write_rows


def test_oversize_cells_are_counted() -> None:
    """★ 核心：两个超长值 ⇒ 计数 2。"""
    buf = io.StringIO()
    count = _write_rows(
        buf, ["a", "b"],
        [{"a": "x" * (40000), "b": "ok"}, {"a": "y", "b": "z" * 40000}],
    )
    assert count == 2, f"计数错了：{count}"


def test_normal_cells_count_zero() -> None:
    """★ 反向对照：不超长时返回 0。"""
    buf = io.StringIO()
    count = _write_rows(buf, ["a"], [{"a": "short"}, {"a": 123}, {"a": None}])
    assert count == 0, f"普通值被计成截断：{count}"


def test_truncated_output_respects_the_limit() -> None:
    """★ 反向对照：截断本身不能被计数逻辑弄坏。"""
    buf = io.StringIO()
    _write_rows(buf, ["a"], [{"a": "z" * (_MAX_CELL_CHARS + 5000)}])
    line = buf.getvalue().splitlines()[1]
    # 引号 + 换行符之外的正文部分不得超过上限
    assert len(line.strip('"\r\n')) == _MAX_CELL_CHARS, len(line)


def test_limit_matches_table_io() -> None:
    """★ 两个出口必须用**同一个上限**，否则同一份数据两次导出长度不同。"""
    import omnicrawler.services.table_io._csv as table_io

    # ★ 用属性取值（不用 `as` 重命名）—— ruff 的 N811 不允许把常量导成非常量名。
    assert _MAX_CELL_CHARS == table_io._MAX_CELL_CHARS


def test_warning_text_mentions_limit_and_where_full_value_lives() -> None:
    """★ 只说「被截断了」不够 —— 还要指出去哪取完整值。"""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[3]
              / "src" / "omnicrawler" / "pipeline" / "exporters.py").read_text(encoding="utf-8")
    assert "_MAX_CELL_CHARS" in source
    assert "records.jsonl" in source, "警告里没指出完整值在哪"
    assert "截断" in source


def test_export_all_emits_the_warning_end_to_end(tmp_path) -> None:
    """★ 核心：警告必须真的从 `export_all` 里出来 —— 不只是 `_write_rows` 数得对。

    实测教训：我先前用 `run` 跑一个超长页面去验证，结果那条值被**抽取层先截断了**，
    根本没到导出层 ⇒ 警告不出现。`_write_rows` 单测是绿的，端到端却是「看不见」。
    这条测试直接构造一条超长记录走完整导出路径。
    """
    from omnicrawler.core.config import load_config
    from omnicrawler.core.models import CrawlRequest, ExtractedRecord
    from omnicrawler.pipeline.exporters import export_all
    from omnicrawler.state import StateStore

    config_path = tmp_path / "t.yaml"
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
        oversize = "Z" * (_MAX_CELL_CHARS + 7300)
        store.save_records(
            run_id,
            CrawlRequest("https://example.com/a"),
            [ExtractedRecord("https://example.com/a", "item", {"text": oversize})],
        )
        result = export_all(config, store)
    finally:
        store.close()

    warnings = " ".join(result.get("warnings") or [])
    assert "截断" in warnings, f"端到端没出截断警告：{result.get('warnings')}"
    assert str(_MAX_CELL_CHARS) in warnings, warnings
    assert "records.jsonl" in warnings, "警告里没指出完整值在哪"
    csv_path = config.workspace / "output" / "records.csv"
    assert csv_path.is_file()


def test_csv_and_xlsx_are_counted_separately(tmp_path) -> None:
    """★ 同一条超长值在两个格式里各被截一次，但它**只是一个值**。

    实测教训：共用一个计数器时报「2 个单元格」—— 用户会以为有两条坏数据。
    格式不同就得分开说，否则数字本身就是错的。
    """
    from omnicrawler.core.config import load_config
    from omnicrawler.core.models import CrawlRequest, ExtractedRecord
    from omnicrawler.pipeline.exporters import export_all
    from omnicrawler.state import StateStore

    config_path = tmp_path / "t.yaml"
    config_path.write_text(
        "project: {name: t, workspace: work}\n"
        'source: {kind: static_html, seeds: ["https://example.com/"]}\n'
        'http: {user_agent: "t@example.com"}\n'
        "outputs: {csv: true, xlsx: true}\n",
        encoding="utf-8",
    )
    config = load_config(config_path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    store = StateStore(config.workspace / "state.sqlite3")
    try:
        run_id = store.start_run("t", str(config_path))
        store.save_records(
            run_id,
            CrawlRequest("https://example.com/a"),
            [ExtractedRecord("https://example.com/a", "item", {"text": "Z" * 40000})],
        )
        result = export_all(config, store)
    finally:
        store.close()

    warnings = [w for w in (result.get("warnings") or []) if "单元格超过" in w]
    csv_warnings = [w for w in warnings if "CSV" in w]
    xlsx_warnings = [w for w in warnings if "XLSX" in w]
    assert len(csv_warnings) == 1, warnings
    assert len(xlsx_warnings) == 1, warnings
    # ★ 每条都必须说「1 个」，不能是 2 —— 那是把同一个值数了两遍。
    assert "有 1 个单元格" in csv_warnings[0], csv_warnings[0]
    assert "有 1 个单元格" in xlsx_warnings[0], xlsx_warnings[0]


def test_auxiliary_xlsx_sheets_are_counted_too(tmp_path) -> None:
    """★ 辅助 sheet（质量/抓取清单/错误记录）也用 `_excel_cell`，截断同样要计。

    实测盲点：只有主 sheet 计数时，辅助 sheet 里的超长值被截了却**不算**。
    那是「同一件事只算一半」。
    """
    from omnicrawler.core.config import load_config
    from omnicrawler.pipeline.exporters import export_all
    from omnicrawler.state import StateStore

    config_path = tmp_path / "t.yaml"
    config_path.write_text(
        "project: {name: t, workspace: work}\n"
        'source: {kind: static_html, seeds: ["https://example.com/"]}\n'
        'http: {user_agent: "t@example.com"}\n'
        "outputs: {csv: false, xlsx: true}\n",
        encoding="utf-8",
    )
    config = load_config(config_path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    store = StateStore(config.workspace / "state.sqlite3")
    try:
        run_id = store.start_run("t", str(config_path))
        # 直接往 responses 写一条超长 raw_path —— 它进「抓取清单」sheet
        store.conn.execute(
            "INSERT INTO responses(run_id, request_fingerprint, url, final_url, status_code,"
            " content_type, size_bytes, content_sha256, raw_path, changed, elapsed_seconds, fetched_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, "fp1", "https://example.com/a", "https://example.com/a", 200,
             "text/html", 1, "x", "P" * 40000, 0, 0.1, "2026-12-03"),
        )
        store.conn.commit()
        result = export_all(config, store)
    finally:
        store.close()

    warnings = [w for w in (result.get("warnings") or []) if "XLSX" in w and "单元格" in w]
    assert warnings, result.get("warnings")
    # ★ 只要这条辅助 sheet 的值被截了，就必须算进 XLSX 的计数里。
    assert "有 1 个单元格" in warnings[0], warnings[0]
