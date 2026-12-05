"""B2-4：worker 真实日志进 GUI 控制台 + 运行摘要卡四行 + 钳制事实有读者。

三条判据，各自对应一处「写了但没人读」：

1. **`_poll` 必须把 worker 真实日志行转发出去**，级别只用 `LogParser` 算出的 level。
   此前 `parse_line()` 的返回值被丢弃，而 `log_line` 的 emit 全是宿主自造句 ——
   robots 拒绝、字段级选择器失败、crawl-delay 钳制 WARNING 全都不进 GUI。
2. **终态必须给出四行摘要卡**（拿到 / 漏了 / 被拒 / 节奏），缺 `pipeline_summary.json`
   时降级而不是崩。
3. **`crawl_delay_clamped` 必须有非写入消费点** —— 写进去的那份必须有人读。

★ 每条守卫都做过反向断言（装回缺口必红），见交付报告。
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("PySide6")

from omnicrawler.gui.runner.run_summary import (
    CRAWL_DELAY_CLAMP_METRIC,
    audit_rejections,
    build_run_summary_card,
    clamped_origins,
    error_center_rejections,
    load_pipeline_summary,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SOURCE_ROOT = REPO_ROOT / "src" / "omnicrawler"
GUI_ROOT = SOURCE_ROOT / "gui"


# ── 1. worker 真实日志进控制台 ──────────────────────────────────────


def _runner_with_log(tmp_path: Path, text: str):
    """建一个 runner，指向一份已经写好的 worker 日志。"""
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui.runner.worker_task_runner import WorkerTaskRunner

    app = QApplication.instance() or QApplication([])
    runner = WorkerTaskRunner(project_root=tmp_path)
    runner._backend = SimpleNamespace(status=lambda: {"status": "running"})
    log_path = tmp_path / "logs" / "local-worker.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(text, encoding="utf-8")
    runner._log_path = log_path
    runner._workspace = tmp_path
    runner._log_offset = 0
    lines: list[tuple[str, str]] = []
    runner.log_line.connect(lambda message, level: lines.append((message, level)))
    return runner, lines, app


def test_worker_warning_line_reaches_console_with_parsed_level(tmp_path: Path) -> None:
    """★ 喂一行 WARNING 给 `_poll` ⇒ 必须收到 level=warn。

    这条是反向断言的靶子：把 `_drain_worker_log` 里那行 `log_line.emit(line, ...)`
    删掉，本用例必须红。
    """
    runner, lines, app = _runner_with_log(
        tmp_path,
        "WARNING: robots.txt 声明 Crawl-delay=3600 秒，超过上限 60 秒；按 60 秒执行\n",
    )
    runner._poll()
    runner._poller.stop()
    app.processEvents()

    assert lines, "worker 真实日志行没有进控制台 —— 宿主自造句之外什么都没有"
    message, level = lines[0]
    assert "Crawl-delay=3600" in message
    assert level == "warn", f"级别必须取 LogParser 的判定，实际 {level!r}"


def test_worker_error_and_info_lines_keep_parser_levels(tmp_path: Path) -> None:
    """级别判据只有一个来源：LogParser。三档都要照它走，不得二次猜。"""
    runner, lines, app = _runner_with_log(
        tmp_path,
        "ERROR: 提取失败 https://example.org/a: ExtractionError\n"
        "INFO: [1/10] 200 https://example.org/a\n"
        "抓取失败 https://example.org/b: ConnectionError\n",
    )
    runner._poll()
    runner._poller.stop()
    app.processEvents()

    expected = [
        ("提取失败", "error"),
        ("200", "info"),
        ("抓取失败", "error"),
    ]
    assert len(lines) == len(expected), f"应逐行转发，实际 {lines}"
    for (message, level), (needle, want) in zip(lines, expected, strict=True):
        assert needle in message
        assert level == want, f"{message!r} 的级别应为 {want}，实际 {level!r}"


def test_half_written_line_is_not_consumed_twice(tmp_path: Path) -> None:
    """worker 正在写的那一行（无换行）不消费、不推进 offset。

    `for raw in fh` 会预读缓冲区，`tell()` 落在缓冲区末尾 ⇒ 下一轮丢行；
    这里用 `readline()` + 未闭合即 seek 回去。
    """
    runner, lines, app = _runner_with_log(tmp_path, "完整一行\n半行还没写完")
    runner._poll()
    assert [message for message, _ in lines] == ["完整一行"], "半行不得被消费"

    # 再轮询一次（worker 还没写完）：不得重复发、也不得把半行当整行发
    runner._poll()
    assert [message for message, _ in lines] == ["完整一行"], "offset 推进到了半行之后 ⇒ 下一轮会丢行"

    with runner._log_path.open("a", encoding="utf-8", newline="") as handle:
        handle.write("——现在写完了\n第三行\n")
    runner._poll()
    runner._poller.stop()
    app.processEvents()

    assert [message for message, _ in lines] == ["完整一行", "半行还没写完——现在写完了", "第三行"]


def test_log_stats_have_a_production_consumer(tmp_path: Path) -> None:
    """`LogParser.get_stats()` 此前生产调用方为零；现在摘要卡的降级路径读它。"""
    runner, _lines, app = _runner_with_log(tmp_path, "提取记录: 45\n采集页面: 3\n")
    runner._poll()
    runner._poller.stop()
    app.processEvents()

    assert runner._parser.get_stats() == {"records": 45, "pages": 3}
    # 没有 pipeline_summary.json ⇒ 摘要卡必须降级到日志统计，而不是崩或报 0
    runner._emit_run_summary()
    rows = runner.summary_rows
    assert len(rows) == 4
    assert "45" in rows[0][0] and "3" in rows[0][0]
    assert "未找到运行摘要文件" in rows[0][0], "降级必须如实说明来源"


def test_drain_uses_parser_level_not_a_second_guess() -> None:
    """源码守卫：级别只能来自 `parse_line` 的返回值。"""
    source = (GUI_ROOT / "runner" / "worker_task_runner.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forwarded = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "emit" or len(node.args) != 2:
            continue
        if ast.unparse(node.func.value) != "self.log_line":
            continue
        second = node.args[1]
        if isinstance(second, ast.Subscript) and ast.unparse(second.value) == "parsed":
            forwarded = True
    assert forwarded, (
        "worker 日志转发必须用 parsed[level] 作级别判据（LogParser 是唯一来源）"
    )


# ── 2. 运行摘要卡四行 ──────────────────────────────────────────────


def _summary(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "run_id": "run-1",
        "status": "partial_success",
        "processed": 3,
        "records": 12,
        "responses": 3,
        "errors": 2,
        "coverage": {"known_discovery_gaps": 4, "workspace_unfinished_requests": 5},
        "egress_audit": {"enabled": True, "path": "", "write_failures": 0},
        "export": {"error_center": {"groups": [
            {"category": "access_policy", "error_type": "PermissionError",
             "message": "robots.txt不允许抓取此地址", "count": 2},
            {"category": "network_transient", "error_type": "TimeoutError",
             "message": "connect timeout", "count": 7},
        ]}},
        "metrics": {"json": "", "prometheus": ""},
    }
    payload.update(overrides)
    return payload


def test_card_has_exactly_four_lines_in_fixed_order() -> None:
    rows = build_run_summary_card(_summary())
    assert len(rows) == 4, f"摘要卡必须固定四行，实际 {len(rows)}"
    for (text, _level), label in zip(rows, ("拿到", "漏了", "被拒", "节奏"), strict=True):
        assert text.startswith("【运行摘要】"), text
        assert label in text, f"第 {label} 行缺失：{text}"


def _metrics_file(tmp_path: Path, counters: list[dict[str, Any]]) -> Path:
    """落一份 `output/metrics.json`（节奏一行的数据来源）。"""
    import json as _json

    output = tmp_path / "output"
    output.mkdir(parents=True, exist_ok=True)
    path = output / "metrics.json"
    path.write_text(_json.dumps({"counters": counters}), encoding="utf-8")
    return path


def test_card_reports_got_missed_rejected_and_pace(tmp_path: Path) -> None:
    metrics = _metrics_file(tmp_path, [])
    rows = build_run_summary_card(_summary(metrics={"json": str(metrics), "prometheus": ""}))
    got, missed, rejected, pace = (text for text, _ in rows)

    assert "12" in got and "3" in got, got
    assert "2" in missed and "4" in missed and "5" in missed, missed
    # robots 类错误算「被拒」；网络超时**不**算（那是抓取失败，不是被策略拒绝）
    assert "robots 2" in rejected, rejected
    assert "错误记录中策略类 2 条" in rejected, rejected
    assert "没有站点被 Crawl-delay 钳制" in pace, pace


def test_card_does_not_claim_no_clamp_when_metrics_are_absent() -> None:
    """★ 拿不到指标文件时**不许**说「没有钳制」——那是把「没读到」当成事实。"""
    rows = build_run_summary_card(_summary())
    pace, level = rows[3]
    assert "没有站点被 Crawl-delay 钳制" not in pace, pace
    assert "无法判断" in pace, pace
    assert level == "warn"


def test_card_does_not_report_zero_gaps_when_coverage_is_absent() -> None:
    """★ 失败路径落盘的 summary 没有 coverage 段 ⇒ 不许报「已知遗漏链接 0」。"""
    payload = _summary()
    payload.pop("coverage")
    rows = build_run_summary_card(payload)
    missed, level = rows[1]
    assert "已知遗漏链接 0" not in missed, missed
    assert "读不到" in missed, missed
    assert level == "warn"


def test_card_levels_flag_problems_as_warn(tmp_path: Path) -> None:
    metrics = _metrics_file(tmp_path, [])
    rows = build_run_summary_card(_summary(metrics={"json": str(metrics), "prometheus": ""}))
    levels = {
        label: level
        for (text, level), label in zip(rows, ("拿到", "漏了", "被拒", "节奏"), strict=True)
        if text
    }
    assert levels["拿到"] == "info"
    assert levels["漏了"] == "warn", "有错误记录/遗漏链接时必须告警"
    assert levels["被拒"] == "warn", "有策略拦截时必须告警"
    assert levels["节奏"] == "info"


def test_card_degrades_without_summary_file(tmp_path: Path) -> None:
    """缺 `pipeline_summary.json` 必须降级：四行都在，且明说读不到 —— 不崩、不报 0。"""
    assert load_pipeline_summary(tmp_path) is None
    rows = build_run_summary_card(None, log_stats={})
    assert len(rows) == 4
    assert all("读不到运行摘要" in text or "未找到运行摘要文件" in text for text, _ in rows), rows
    assert any(level == "warn" for _text, level in rows), "读不到必须告警，不能装成一切正常"


def test_card_degrades_on_corrupt_summary(tmp_path: Path) -> None:
    """坏 JSON 也降级（落盘数据不是可信输入）。"""
    output = tmp_path / "output"
    output.mkdir(parents=True, exist_ok=True)
    (output / "pipeline_summary.json").write_text("{not-json", encoding="utf-8")
    assert load_pipeline_summary(tmp_path) is None


def test_card_pace_line_reports_clamped_origin(tmp_path: Path) -> None:
    """节奏一行读 `metrics.json` 里登记的钳制事实（声明值 → 生效值）。"""
    metrics = _metrics_file(tmp_path, [{
        "name": CRAWL_DELAY_CLAMP_METRIC,
        "labels": {"origin": "https://slow.test", "declared": "3600.0", "effective": "60.0"},
        "value": 2,
    }])
    summary = _summary(metrics={"json": str(metrics), "prometheus": ""})
    rows = build_run_summary_card(summary)
    pace = rows[3][0]
    assert rows[3][1] == "warn"
    assert "slow.test" in pace and "3600.0" in pace and "60.0" in pace, pace


def test_audit_rejections_split_by_reason(tmp_path: Path) -> None:
    import json as _json

    path = tmp_path / "egress-audit.jsonl"
    rows = [
        {"event": "blocked", "url": "https://a.test", "reason": "robots.txt不允许抓取"},
        {"event": "blocked", "url": "https://b.test", "reason": "网络请求预算已用尽"},
        {"event": "blocked", "url": "https://c.test", "reason": "凭据不能发送到c.test用于fetch"},
        {"event": "blocked", "url": "https://d.test", "reason": "超出种子站点"},
        {"event": "authorized", "url": "https://e.test"},
    ]
    path.write_text(
        "".join(_json.dumps(row, ensure_ascii=False) + "\n" for row in rows) + "not-json\n",
        encoding="utf-8",
    )
    counts, total = audit_rejections(path)
    assert total == 4, "只数 blocked；authorized 与坏行都不算"
    assert counts["robots"] == 1 and counts["budget"] == 1
    assert counts["credential"] == 1 and counts["scope"] == 1


def test_missing_audit_file_yields_zero_not_a_crash(tmp_path: Path) -> None:
    counts, total = audit_rejections(tmp_path / "nope.jsonl")
    assert total == 0 and all(value == 0 for value in counts.values())


def test_error_center_rejections_ignores_non_policy_errors() -> None:
    counts = error_center_rejections(_summary())
    assert counts["robots"] == 2
    assert sum(counts.values()) == 2, "网络超时不该被算成「被拒」"


def test_clamped_origins_tolerates_bad_payload(tmp_path: Path) -> None:
    path = tmp_path / "metrics.json"
    path.write_text('{"counters": "not-a-list"}', encoding="utf-8")
    assert clamped_origins(path) == []
    assert clamped_origins(tmp_path / "absent.json") == []


# ── 3. 写进去的那份必须有人读 ──────────────────────────────────────


#: 钳制事实的**写入方**（唯一）：`request.meta[...]` + 指标计数器都在这里登记。
CLAMP_WRITER = SOURCE_ROOT / "pipeline" / "_fetch.py"
#: 写入方登记的指标名；消费方必须按**同一个名字**读（改名不同步即断）。
CLAMP_METRIC_NAME = "omnicrawler_crawl_delay_clamped_total"


def _write_target_keys(tree: ast.AST) -> set[int]:
    """收集「作为赋值目标的 Subscript 的 slice 常量」的行号 —— 那是写入，不是读取。"""
    lines: set[int] = set()
    for node in ast.walk(tree):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        elif isinstance(node, ast.AugAssign):
            targets = [node.target]
        for target in targets:
            if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
                lines.add(target.slice.lineno)
    return lines


def _crawl_delay_clamped_readers() -> list[str]:
    """钳制事实的**非写入**消费点：写入方之外、且不在赋值目标里的引用。

    ★ 判据要同时认两种载体：
    * `request.meta["crawl_delay_clamped"]` 这个键（读位置）；
    * 写入方登记的指标名 `omnicrawler_crawl_delay_clamped_total`（任何非写入模块引用它）。

    写入方自己**整文件排除**：它既是写入点也是登记点，算进「读者」会让这条
    守卫恒真（本轮反向断言实测抓到过这个假绿）。
    """
    readers: list[str] = []
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        if path == CLAMP_WRITER:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        write_lines = _write_target_keys(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if node.lineno in write_lines:
                continue
            if node.value in {"crawl_delay_clamped", CLAMP_METRIC_NAME}:
                readers.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{node.lineno}")
    return readers


def test_crawl_delay_clamped_has_a_non_write_consumer() -> None:
    """★ `crawl_delay_clamped` 必须至少有一个**非写入**消费点。

    全仓唯一写入点是 `pipeline/_fetch.py`（写 `request.meta` + 指标计数器）。
    判据与 `check_source_wiring` 同范式：只认「有人读」，不认「有人写」。
    """
    assert "crawl_delay_clamped" in CLAMP_WRITER.read_text(encoding="utf-8"), (
        "写入点不见了 —— 这条守卫的前提没了"
    )

    readers = _crawl_delay_clamped_readers()
    assert readers, (
        "crawl_delay_clamped 只有写入点、没有任何消费点 —— "
        "「钳制可见化」在 GUI 侧断死。",
        "必须有至少一处读取（例如 metrics 计数器 / 摘要卡的节奏一行）。",
    )


def test_clamp_metric_is_registered_where_it_is_written() -> None:
    """写入方必须把钳制事实登记进指标（`metrics.json` 的 counters）。"""
    writer = CLAMP_WRITER.read_text(encoding="utf-8")
    assert CRAWL_DELAY_CLAMP_METRIC == CLAMP_METRIC_NAME, (
        "摘要卡读的指标名与写入方登记的名字漂移了 —— 节奏一行会静默读不到数据",
    )
    assert CLAMP_METRIC_NAME in writer, (
        f"pipeline/_fetch.py 没有登记 {CLAMP_METRIC_NAME} —— "
        "摘要卡的「节奏」一行就没有数据来源",
    )


def test_summary_card_reads_the_clamp_metric() -> None:
    """消费方必须真读那个计数器（不是只在别处写了同名字符串）。"""
    summary_module = (GUI_ROOT / "runner" / "run_summary.py").read_text(encoding="utf-8")
    assert CRAWL_DELAY_CLAMP_METRIC in summary_module
    assert "counters" in summary_module, "必须读 metrics.json 的 counters 段"


def test_gui_reads_pipeline_summary() -> None:
    """★ `gui/` 下必须有 `pipeline_summary` 的**真实读取点**（此前实测命中 0）。

    判据是「有一次真实的 `load_pipeline_summary(...)` 调用」，不是「文件里出现过
    这个字符串」—— 后者一个注释就能满足，等于给守卫留了个口子。
    """
    calls = [
        f"{path.relative_to(REPO_ROOT).as_posix()}:{node.lineno}"
        for path in sorted(GUI_ROOT.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "load_pipeline_summary"
    ]
    assert calls, (
        "gui/ 下没有任何 pipeline_summary 的真实读取调用 —— 运行摘要仍然没有读者",
    )


# ── 4. 摘要卡 widget 与接线 ──────────────────────────────────────────


def test_card_widget_renders_four_rows_and_has_accessible_name() -> None:
    """摘要卡 widget：四行都填上、且有无障碍名（GUI 约定门禁按类判）。"""
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui.runner.run_summary_card import RunSummaryCard

    app = QApplication.instance() or QApplication([])
    card = RunSummaryCard()
    assert card.accessibleName(), "摘要卡必须有无障碍名"
    assert card.isHidden(), "没有运行结果时不应占版面"

    rows = build_run_summary_card(_summary())
    card.show_rows(rows)
    assert not card.isHidden()
    assert len(card.lines) == 4
    for line, (text, _level) in zip(card.lines, rows, strict=True):
        assert line == text

    card.clear_summary()
    assert card.isHidden() and card.lines == ["", "", "", ""]
    app.processEvents()


def test_monitor_page_mounts_the_summary_card() -> None:
    """★「运行与历史」页必须真的把摘要卡挂到主窗口属性上。

    判据用 AST 认**精确的字典键赋值**（`mw.__dict__["_run_summary_card"] = ...`），
    不用子串 —— 否则改成 `_run_summary_card_unused` 这种名字也能过，
    而 `run_controller` 读的是精确名，卡片就永远拿不到数据（本轮反向断言实测抓到）。
    """
    tree = ast.parse((GUI_ROOT / "delegates" / "central_area.py").read_text(encoding="utf-8"))
    mounted = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Subscript):
                continue
            if isinstance(target.slice, ast.Constant) and target.slice.value == "_run_summary_card":
                mounted = True
    assert mounted, (
        "central_area 没有把摘要卡挂成 `_run_summary_card` —— run_controller 读不到它",
    )


def test_run_controller_pulls_summary_on_terminal_state() -> None:
    """终态回调必须把摘要拉进卡片；且是**拉取**（runner 会被重建，推送会失效）。"""
    source = (GUI_ROOT / "delegates" / "run_controller.py").read_text(encoding="utf-8")
    assert "refresh_run_summary" in source
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "on_task_state_changed":
            body = ast.unparse(node)
            assert "refresh_run_summary()" in body, "终态回调没有刷新摘要卡"
            break
    else:
        pytest.fail("run_controller 里找不到 on_task_state_changed")


def test_runner_exposes_summary_rows_for_pull() -> None:
    """runner 侧必须暴露 `summary_rows`（GUI 拉取的数据源）。"""
    source = (GUI_ROOT / "runner" / "worker_task_runner.py").read_text(encoding="utf-8")
    assert "def summary_rows" in source


def test_runner_emits_summary_on_terminal_state(tmp_path: Path) -> None:
    """终态时必须算好摘要卡（哪怕这次没有 summary 文件）。"""
    runner, _lines, app = _runner_with_log(tmp_path, "INFO: 收尾\n")
    runner._backend = SimpleNamespace(status=lambda: {"status": "succeeded", "records": 2})
    runner._poll()
    app.processEvents()

    assert not runner._poller.isActive()
    assert len(runner.summary_rows) == 4, runner.summary_rows
