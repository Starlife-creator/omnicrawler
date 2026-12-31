"""GUI 后台 worker 集合 —— 全部基于 :class:`BackgroundWorker`（长期债收敛 / S3.1.1）。

本模块取代历史上并存的两套 worker 实现：

- ``gui/background_workers.py``：组合根用的短任务 worker（站点识别 / 操作录制 / 小样本试跑）
- ``gui/async_workers.py``：数据密集任务 worker（CSV 加载与索引、JSONL 证据查找）

统一约定（由 :class:`BackgroundWorker` 提供）：

- 子类实现 :meth:`~BackgroundWorker.work`，在工作线程执行；
- **结果经带类型的专用信号回传**（覆写 :meth:`~BackgroundWorker._emit_result`），
  在复用统一生命周期（取消 / 失败 / 清理）的同时**不丢失信号类型信息**；
  未覆写时回落到通用 ``succeeded(object)``；
- 异常经 ``failed(str)`` 回传，不伪造成功；取消统一用 ``requestInterruption()``；
- **终态契约（每次运行恰好一个终态）**：结果信号（``succeeded`` 或覆写 :meth:`_emit_result`
  后的专用信号）／ ``failed`` ／ ``interrupted`` 三者**互斥且必居其一**。取消属**正常终态**
  （对应计划 §3.3 的 ``cancelling → cancelled``），调用方应据此复位进行中状态，而非当作错误；
- ``finished`` 信号可用于释放调用方持有的引用。

**关于本模块保留的两类「未接线」worker**：``SqliteQueryWorker`` / ``TemplateCombineWorker``
当前没有调用点，但它们**不是遗留垃圾，而是尚未接线的能力**，各自对应一条仍然开放的
文档化需求（见各类 docstring 中的出处）。删除它们等于删除需求本身，因此一律保留并
显式标注为「待接线」。（``JsonlLoadWorker`` 已接线到 ``views/task_history.py``。）

历史上 ``async_workers.AsyncWorkerManager`` 的线程簿记与 5 个便捷入口已删除，依据是：
其唯一职责「统一取消」已由视图侧实现等价替代——视图把 worker 挂进 MainWindow 的对象树
（``parent=self``，视图本身经布局 reparent 进主窗口），``MainWindow._background_threads()``
用 ``findChildren(QThread)`` 全覆盖，closeEvent 走延后关闭流程；且其便捷入口从未被任何
调用点使用（``_active_workers`` 恒空），关闭时的 ``cancel_all()`` 实为空操作。
相关依据与遗留风险已写入《优化方案.md》。
"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from collections import deque
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal

from .background_worker import BackgroundWorker


class SiteInspectionWorker(BackgroundWorker):
    """站点智能识别后台任务。

    ``succeeded`` 载荷为 ``(report_dict, url)`` 元组；``failed`` 载荷为错误文本。
    """

    def __init__(
        self,
        url: str,
        intent: str = "",
        robots_fail_closed: bool = True,
        fetcher: Any | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.url = url
        self.intent = intent
        self.robots_fail_closed = robots_fail_closed
        self.fetcher = fetcher

    def work(self) -> Any:
        from ...sources.site_inspector import inspect_url
        from ...templates.template_catalog import bundled_template_catalog

        report = inspect_url(
            self.url,
            bundled_template_catalog(),
            intent=self.intent,
            robots_fail_closed=self.robots_fail_closed,
            fetcher=self.fetcher,
        ).to_dict()
        return report, self.url


class PageAnalyzeWorker(BackgroundWorker):
    """抓一页并用**产品自带分析器**推断列表容器与字段（「分析页面并填字段」）。

    为什么要有它：GUI 的「启发式补全字段」只追加**通用**规则（`h1`/`a`/`.author`…），
    与目标页无关；而产品其实有一套能按页面结构推断容器与真实选择器的分析器
    （`extraction/intelligent_scraper.py`，CLI 的 `analyze` 用的就是它），
    此前**在 GUI 里完全用不到**。这个 worker 把它接进表单。

    取页面走 `sources.site_inspector.fetch_page_html` —— **SSRF / 重定向 / 大小 / robots
    守卫与 crawl 完全一致**，避免出现第二条无守卫的抓取路径。

    ``succeeded`` 载荷：``(report, url)``；report 形如
    ``{"item_selector": "div.item", "fields": [{"name", "selector", "attribute"}], ...}``。
    """

    def __init__(
        self,
        url: str,
        *,
        timeout_seconds: float = 20.0,
        robots_fail_closed: bool = True,
        allow_private_network: bool = False,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.url = url
        self.timeout_seconds = timeout_seconds
        self.robots_fail_closed = robots_fail_closed
        self.allow_private_network = allow_private_network

    def work(self) -> Any:
        from ...extraction.extractors import decode_body
        from ...extraction.intelligent_scraper import _is_chrome_path, analyze_page
        from ...extraction.intelligent_scraper.result_quality import count_meaningful_fields
        from ...sources.site_inspector import fetch_analysis_page

        result, rendered, analysis_error = fetch_analysis_page(
            self.url,
            timeout_seconds=self.timeout_seconds,
            robots_fail_closed=self.robots_fail_closed,
            allow_private_network=self.allow_private_network,
        )
        html, final_url = decode_body(result), result.final_url or self.url
        analysis = analyze_page(html, final_url)
        if analysis_error:
            raise RuntimeError(analysis_error)
        fields: list[dict[str, Any]] = []
        item_selector = ""
        for field in analysis.fields:
            if field.get("is_container"):
                item_selector = str(field.get("selector") or "")
                continue
            fields.append({
                "name": str(field.get("name") or ""),
                "selector": str(field.get("selector") or ""),
                "attribute": str(field.get("attribute") or ""),
                "all": bool(field.get("all", False)),
            })
        return {
            "url": final_url or self.url,
            "rendered": rendered,
            "page_type": analysis.page_type,
            "confidence": analysis.confidence,
            "item_selector": item_selector,
            "fields": fields,
            "pagination": analysis.pagination,
            "follow_xpath": str((analysis.pagination or {}).get("xpath") or "") if (analysis.pagination or {}).get("type") == "next_link" else "",
            # 复用分析器自己的"页面框架"判据（`_is_chrome_path`：aside/nav/footer）：
            # 只在导航/侧边栏里找到重复元素时，那不是业务列表 ——
            # GUI 据此**不填容器并警告**，而不是把侧边栏当成列表交给用户。
            "container_is_chrome": bool(item_selector) and _is_chrome_path(item_selector),
            # ★ 2026-11-27：`内容_<tag>` 是「认不出语义」的兜底名（见
            #   `result_quality.FALLBACK_PREFIX`）。**全是兜底名**意味着这份分析
            #   没认出任何业务字段 —— 用户拿到的会是一列列 `内容_span`。
            #   CLI 侧已有 `结论: 未找到业务列表`；GUI 侧此前**完全没提示**，
            #   于是同一个坑在图形界面上更隐蔽（没有任何 stderr 可看）。
            #   这里把计数带出去，由视图决定怎么提示（不在 worker 里弹窗）。
            "meaningful_field_count": count_meaningful_fields(
                [str(item.get("name") or "") for item in fields]
            ),
            "total_field_count": len(fields),
        }, self.url


class ActionRecorderWorker(BackgroundWorker):
    """网页操作录制后台任务。"""

    def __init__(self, url: str, output: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._url = url
        self._output = output

    def work(self) -> Any:
        from ...fetching.action_recorder import record_with_playwright

        return record_with_playwright(self._url, self._output)


class SampleRunWorker(BackgroundWorker):
    """小样本试跑后台任务（独立工作区，不改变正式任务断点）。"""

    def __init__(
        self, config_path: Path, pages: int = 3, parent: QObject | None = None, *,
        expected_sha256: str,
    ) -> None:
        from ...core.config import load_config
        from ..i18n import _

        # Read exactly once: the bytes we approve are the bytes we parse.
        path = config_path.resolve()
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise ValueError(_("保存的任务版本已改变，请重新打开核对后试跑。"))
        sample_config = load_config(path, yaml_text=raw.decode("utf-8"))
        super().__init__(parent)
        self._config_path = config_path
        self._config_target = path
        self._expected_sha256 = expected_sha256
        self._pages = pages
        self._sample_config = sample_config

    def input_version_current(self) -> bool:
        from .config_serializer import verify_yaml_version

        try:
            if self._config_path.resolve() != self._config_target:
                return False
            verify_yaml_version(self._config_path, self._expected_sha256)
        except (OSError, RuntimeError, ValueError):
            return False
        return True

    def work(self) -> Any:
        from ...pipeline_ops.preflight import run_sample

        return run_sample(
            self._sample_config, pages=self._pages,
            should_stop=self.isInterruptionRequested,
        )


class CsvLoadWorker(BackgroundWorker):
    """异步 CSV 加载。

    ``finished_loading`` 载荷为 ``(headers, sample_rows, present_counts, total_rows)``：
    表头、抽样行、各字段非空计数与**完整**行数。支持 ``sample_limit`` 限制抽样行数，
    避免大文件占用内存。
    """

    finished_loading = Signal(list, list, dict, int)

    def __init__(
        self,
        path: str | Path,
        *,
        sample_limit: int = 50_000,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._path = Path(path)
        self._sample_limit = sample_limit

    def work(self) -> tuple[list[str], list[dict[str, str]], dict[str, int], int]:
        with self._path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            headers = list(reader.fieldnames or [])
            present = {name: 0 for name in headers}
            sample_rows: list[dict[str, str]] = []
            total = 0

            for row in reader:
                if self.isInterruptionRequested():
                    return headers, sample_rows, present, total
                total += 1
                for name in headers:
                    if str(row.get(name, "")).strip():
                        present[name] += 1
                if total <= self._sample_limit:
                    sample_rows.append(dict(row))

        return headers, sample_rows, present, total

    def _emit_result(self, result: Any) -> None:
        headers, sample_rows, present, total = result
        self.finished_loading.emit(headers, sample_rows, present, total)


#: 与 `result_table.ROWS_PER_PAGE` 保持一致（那里是唯一展示口径）。
ROWS_PER_PAGE = 1000


class CsvIndexWorker(BackgroundWorker):
    """异步 CSV 索引。

    ``first_page_ready`` 先发布一页；``finished_indexing`` 最后发布表头、行数、文件大小与页偏移。供
    CsvStreamModel 流式加载使用。``max_rows`` 为 None 表示完整计数（B9 语义），
    >0 时提前停止扫描。
    """

    first_page_ready = Signal(object, object)  # headers, display rows; never mutated after emission
    finished_indexing = Signal(list, int, float, list)

    def __init__(
        self,
        path: str | Path,
        parent: QObject | None = None,
        *,
        max_rows: int | None = None,
    ) -> None:
        super().__init__(parent)
        self._path = Path(path)
        # S3.1.21：接受 max_rows 参数（调用方传值不再 TypeError）；
        # None 表示完整计数（B9 语义），>0 时提前停止扫描
        self._max_rows = max_rows

    def work(self) -> tuple[list[str], int, float, list[int]]:
        """扫描 CSV：返回表头、总行数、文件大小、**每页起始字节偏移**。

        ★ 2026-11-25：多返回一个「页起始字节偏移」表。

        为什么需要：`CsvStreamModel._load_page` 原先每次翻页都从文件头
        `for _ in range(start): next(reader)` 逐行跳过 —— 翻到第 N 页就要解析
        N×1000 行。实测 10 万行文件：

            第 10 页  3.8 ms
            第 50 页 18.0 ms
            第 99 页 35.7 ms      <- 与页码线性相关

        而它跑在 **GUI 主线程**（`go_to_page` → `beginResetModel` → `_load_page`），
        所以翻页越往后界面卡得越久。

        有了字节偏移表，翻页变成 `fh.seek(offsets[page])` —— 0.6 ms 且与页码无关，
        内容是逐字节相同的（已用内容比对验证）。

        建表成本：10 万行 60 ms，在**后台线程**里做，与已有的一次全文件扫描同一次遍历，
        没有额外 I/O。
        """
        file_size = self._path.stat().st_size
        from .csv_page_index import index_csv_pages
        from .csv_review import CsvGaps

        self.gaps = CsvGaps(self._path)

        headers, total_rows, offsets = index_csv_pages(
            self._path,
            rows_per_page=ROWS_PER_PAGE,
            max_rows=self._max_rows,
            cancelled=self.isInterruptionRequested,
            on_first_page=self.first_page_ready.emit,
            gaps=self.gaps,
        )
        self.gaps.verify()
        return headers, total_rows, float(file_size), offsets

    def _emit_result(self, result: Any) -> None:
        headers, row_count, file_size, offsets = result
        self.finished_indexing.emit(headers, row_count, file_size, offsets)


class JsonlSearchWorker(BackgroundWorker):
    """异步 JSONL 证据查找。

    命中发 ``found(record_id, record)``；未命中（含文件不存在）发
    ``not_found(record_id)``。**未命中不是失败**，因此不占用 ``failed`` 信号。
    """

    found = Signal(str, dict)
    not_found = Signal(str)

    def __init__(
        self,
        jsonl_path: str | Path,
        record_id: str,
        *,
        expected_run_id: str | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._path = Path(jsonl_path)
        self._record_id = record_id
        self._expected_run_id = expected_run_id

    def work(self) -> tuple[str, dict[str, Any] | None]:
        if not self._path.is_file():
            return self._record_id, None
        # ★ 2026-11-27：**先做廉价的子串预筛，再做 json.loads**。
        #
        #   实测 10 万行 JSONL：逐行 `json.loads` 找一条记录约 1.4 s（GUI 后台线程，
        #   用户在此期间看不到任何反馈）。而绝大多数行**根本不含**这个 id ——
        #   子串判断是纳秒级，先筛掉它们，`json.loads` 只落在候选行上。
        #
        #   ★ 子串必须用 **JSON 转义后的形态**：`record_id` 若含引号 / 反斜杠 /
        #     非 ASCII，写进 JSON 时会被转义，直接搜原文会**漏命中**（静默找不到
        #     记录，比慢更糟）。`json.dumps(...)[1:-1]` 得到的正是它在 JSON 里的样子。
        needle = json.dumps(str(self._record_id), ensure_ascii=False)[1:-1]
        with self._path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if self.isInterruptionRequested():
                    return self._record_id, None
                if needle not in line:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    candidate = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(candidate, dict):
                    continue
                if self._expected_run_id is not None and candidate.get("run_id") != self._expected_run_id:
                    continue  # A later row in the declared file can still match this run.
                if str(candidate.get("record_id", "")) == self._record_id:
                    return self._record_id, candidate
        return self._record_id, None

    def _emit_result(self, result: Any) -> None:
        record_id, record = result
        if record is None:
            self.not_found.emit(record_id)
        else:
            self.found.emit(record_id, record)


# ---------------------------------------------------------------------------
# 以下三类曾是「已建成、当前未接线」的能力。2026-09-11 逐项做了**测量**，
# 结论不再是推测，而是可复核的定论（每类的 docstring 里带实测数字与出处）。
#
# 保留策略：**一律保留，不删除**。P0-1 首版曾以「零调用点」为由删除它们
# （见《审查记录》**旧编号** §6.2 之 6 —— 该节已随 2026-09-20 收口归档，现行文稿里没有这个号），那是一次方法论错误——「零调用点」不等于「不需要」。
# ---------------------------------------------------------------------------


class JsonlLoadWorker(BackgroundWorker):
    """异步 JSONL 加载（``finished_loading`` 载荷 ``(records, total_count)``）。

    **已接线（2026-09-11）**：``views/task_history.py`` 现在**按文件大小分流**——
    512 KiB 以内保持同步（维持「调用后即可读 ``_records``」的既有契约，4 处调用点
    与 3 个测试依赖它），超过则交给本类在后台解析。

    接线的实测依据：历史文件只增不减，同步逐行 ``json.loads`` 的耗时随行数线性增长——
    100 行 6.5 ms / 10k 行 29.5 ms / **100k 行 214.6 ms**，最后一种会让界面明显卡住，
    正是 ``audit-20260805/report_gui_core.md``「同步耗时操作阻塞 UI 线程」所指。
    """

    finished_loading = Signal(list, int)

    def __init__(
        self,
        path: str | Path,
        *,
        sample_limit: int = 10_000,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._path = Path(path)
        self._sample_limit = sample_limit

    def work(self) -> tuple[list[dict[str, Any]], int]:
        records: deque[dict[str, Any]] = deque(maxlen=max(0, self._sample_limit))
        total = 0
        with self._path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if self.isInterruptionRequested():
                    return list(records), total
                line = line.strip()
                if not line:
                    continue
                total += 1
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    records.append(record)
        return list(records), total

    def _emit_result(self, result: Any) -> None:
        records, total = result
        self.finished_loading.emit(records, total)


class RecordSearchWorker(BackgroundWorker):
    """记录全文检索后台任务（B4-1）。

    ``finished_search`` 载荷为 :func:`omnicrawler.state.record_fts.search_records` 的
    返回值（dict）。

    ★ 这里**不写检索 SQL**：查询、排序、分页、短语引用与输入校验全部委托给
    ``record_fts.search_records`` —— CLI（经 ``StateStore.search_records``）与 GUI
    共用同一份实现，两个调用面各写一套 SQL 必然漂移。

    ★ 也**不开 StateStore**：按 C-#13，UI 层直连 ``StateStore`` 的点位是有基线的
    （``tools/gates/check_gui_state_threading.py``），新增即判红。本 worker 只用
    ``sqlite3`` 开一个**只读**连接，检索本身不改库。
    """

    finished_search = Signal(object)

    def __init__(
        self,
        db_path: str | Path,
        text: str,
        *,
        run_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._db_path = Path(db_path)
        self._text = text
        self._run_id = run_id
        self._limit = limit
        self._offset = offset

    def work(self) -> dict[str, Any]:
        from ...state.record_fts import search_records

        # 只读 URI：检索不改库，也不该因为「看一眼结果」而顺手建表/迁移。
        connection = sqlite3.connect(
            self._db_path.resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=5.0,
            check_same_thread=False,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.set_progress_handler(self.isInterruptionRequested, 1000)
            try:
                return search_records(
                    connection, self._text,
                    run_id=self._run_id, limit=self._limit, offset=self._offset,
                )
            except sqlite3.OperationalError:
                if not self.isInterruptionRequested():
                    raise
                return {}
        finally:
            connection.close()

    def _emit_result(self, result: Any) -> None:
        self.finished_search.emit(result)


class SqliteQueryWorker(BackgroundWorker):
    """异步 SQLite 查询（``finished_query`` 载荷 ``(column_names, rows)``）。

    **当前未接线——测量后维持「暂缓」判定（2026-09-11）**：
    0.12.0 计划 §7 / W9 的门槛是「找到真实调用方与工作负载」。现在调用方确实存在
    （``gui/views/developer_inspector.py`` 在 GUI 线程里直接开 ``StateStore``
    读运行列表与时间线），于是对它做了负载测量——构造 **200 次运行 / 100k 条状态事件**：

    * ``list_runs(50)`` / ``list_runs(500)``：**0.3 / 0.5 ms**
    * ``run_events(run_id)``（502 条）：**0.7 ms**
    * ``run_stages(run_id)``：0.0 ms

    即真实工作负载下该路径不构成 UI 阻塞，因此**不接线**（保留本类作为路径实现就位）。
    若将来状态库规模或查询复杂度显著上升，应重新测量后再决定。
    """

    finished_query = Signal(list, list)

    def __init__(
        self,
        db_path: str | Path,
        query: str,
        *,
        params: tuple[Any, ...] = (),
        row_limit: int = 10_000,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._db_path = Path(db_path)
        self._query = query
        self._params = params
        self._row_limit = row_limit

    def work(self) -> tuple[list[str], list[dict[str, Any]]]:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(self._query, self._params)
            column_names = [desc[0] for desc in cursor.description] if cursor.description else []
            rows: list[dict[str, Any]] = []
            for i, row in enumerate(cursor):
                if self.isInterruptionRequested():
                    return column_names, rows
                if i >= self._row_limit:
                    break
                rows.append(dict(row))
            return column_names, rows
        finally:
            conn.close()

    def _emit_result(self, result: Any) -> None:
        column_names, rows = result
        self.finished_query.emit(column_names, rows)


class TemplateCombineWorker(BackgroundWorker):
    """异步模板组合（``finished_combining`` 载荷为合并后的配置对象）。

    **当前未接线——但这是测量后的结论，不是遗漏（2026-09-11）**：
    审计建议「模板发现走后台线程」，而 ``main.py`` 的 ``discover_templates(force=True)``
    与 ``bundled_template_catalog(...)`` 仍在主线程执行。实测其成本：

    * ``bundled_template_catalog()`` + ``discover()``：**76 个模板 / 0.4 ms**；
    * 用户模板目录按 50 个文件估算，量级仍在毫秒内。

    主线程成本低于一帧预算，异步化只会增加状态与竞态而无用户可感收益，故**不接线**。
    若将来模板规模或磁盘延迟显著变化（例如目录含数百个大文件或位于慢速网络盘），
    应重新测量后再决定。
    """

    finished_combining = Signal(object)

    def __init__(
        self,
        template_loader: Any,
        template_names: list[str],
        *,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._loader = template_loader
        self._names = template_names

    def work(self) -> Any:
        if self.isInterruptionRequested():
            return None
        return self._loader.combine(self._names)

    def _emit_result(self, result: Any) -> None:
        self.finished_combining.emit(result)
