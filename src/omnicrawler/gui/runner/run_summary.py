"""运行摘要卡：把 worker 落盘的运行结果读成**固定四行**。

## 为什么需要它

`pipeline/_exports.py` 每轮都写 `output/pipeline_summary.json`（含 coverage /
egress_audit / storage_warnings / notifications / adaptive / template_health），
而 GUI 此前**从不读它** —— 用户跑完一次任务只能看到「已完成 / 部分成功 + 行数」，
问不出：几个请求失败、哪些被 robots / 范围拒绝、是否被预算截断、
站点声明 3600 秒而我们按 60 秒跑。

## 判据

* **固定四行**：拿到（记录数 / 页数）、漏了（错误 + 已知遗漏链接 + 未完成请求）、
  被拒（robots / 范围 / 预算 / 凭据）、节奏（本轮是否有 origin 被 crawl-delay 钳制）。
* **缺文件必须降级**：没有 `pipeline_summary.json` 时不崩，退回 worker 日志统计
  （`LogParser.get_stats()`）；连日志统计也没有就**明说读不到**，不报 0
  —— 「读不出」与「真的是 0」必须分得开。
* **节奏一行**读 `metrics.json` 里的 `omnicrawler_crawl_delay_clamped_total`
  计数器：那是 `pipeline/_fetch.py` 登记钳制事实的地方。写进去的那份必须有人读。

本模块不依赖 Qt，可直接单测。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...core.export_policy import failed_exporter_names
from ...core.safe_data import safe_json_loads
from ..i18n import _

#: `pipeline/_fetch.py` 登记「crawl-delay 被上限钳制」的指标名（唯一真源）。
CRAWL_DELAY_CLAMP_METRIC = "omnicrawler_crawl_delay_clamped_total"

#: 摘要卡前缀：让这四行在日志控制台里可被一眼认出（也便于过滤与导出后检索）。
CARD_PREFIX = _("【运行摘要】")

#: 被拒原因分类。**这些是匹配用的关键词、不是界面文案**，故不经 _()：
#: 译成英文会让匹配失效（审计 reason 与错误文本都是中文原文）。
#: 每一行都带 noqa —— i18n 门禁按行判，不带就会被当成未包裹的界面文案。
_REJECTION_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("robots", ("robots",)),  # noqa
    ("scope", ("超出种子站点", "deny_patterns", "allow_patterns", "allow_domains", "域名未获批准", "端口未获批准", "网络协议或目标无效", "写操作保护", "私有地址", "private")),  # noqa
    ("budget", ("预算", "熔断", "budget")),  # noqa
    ("credential", ("凭据", "credential")),  # noqa
)

#: 展示用标签（界面文案，经 _() 包裹）。
_REJECTION_LABELS: dict[str, str] = {
    "robots": _("robots"),
    "scope": _("范围"),
    "budget": _("预算"),
    "credential": _("凭据"),
    "other": _("其他"),
}


def _as_int(value: Any) -> int:
    """宽容取整：summary 是**落盘数据**，不是可信输入。"""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _empty_counts(include_other: bool = False) -> dict[str, int]:
    keys = [key for key, _ in _REJECTION_RULES]
    if include_other:
        keys.append("other")
    return dict.fromkeys(keys, 0)


def load_pipeline_summary(workspace: Path | None) -> dict[str, Any] | None:
    """读 `output/pipeline_summary.json`；缺文件 / 坏 JSON 一律返回 `None`。

    返回 `None` **不等于「本次没有错误」** —— 调用方必须走降级分支并如实说明。
    """
    if workspace is None:
        return None
    path = workspace / "output" / "pipeline_summary.json"
    if not path.is_file():
        return None
    try:
        payload = safe_json_loads(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    return payload if isinstance(payload, dict) else None


def _classify_rejection(text: str) -> str:
    lowered = text.casefold()
    for key, keywords in _REJECTION_RULES:
        if any(word.casefold() in lowered for word in keywords):
            return key
    return "other"


def audit_rejections(path: Path | None) -> tuple[dict[str, int], int]:
    """出网审计里 `event == "blocked"` 的条数，按原因分类。

    返回 `(各分类计数, blocked 总数)`；文件缺失时全 0（由调用方决定怎么表述）。
    """
    counts = _empty_counts(include_other=True)
    if path is None or not path.is_file():
        return counts, 0
    total = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                item = safe_json_loads(line)
                if not isinstance(item, dict) or str(item.get("event", "")) != "blocked":
                    continue
                total += 1
                counts[_classify_rejection(str(item.get("reason", "")))] += 1
    except OSError:
        return counts, total
    return counts, total


def error_center_rejections(summary: dict[str, Any]) -> dict[str, int]:
    """错误中心里**策略类**（robots / 范围 / 预算 / 凭据）的条数。

    只数能归进这四类的；网络超时之类的错误归 `other`，**不**算「被拒」
    —— 那会把「抓取失败」和「被策略拒绝」混成同一个数字。
    """
    counts = _empty_counts()
    export = summary.get("export")
    center = export.get("error_center") if isinstance(export, dict) else None
    groups = center.get("groups") if isinstance(center, dict) else None
    if not isinstance(groups, list):
        return counts
    for group in groups:
        if not isinstance(group, dict):
            continue
        text = " ".join(
            str(group.get(name, "")) for name in ("category", "error_type", "message")
        )
        key = _classify_rejection(text)
        if key == "other":
            continue
        counts[key] += _as_int(group.get("count"))
    return counts


def clamped_origins(metrics_path: Path | None) -> list[dict[str, Any]]:
    """`metrics.json` 里登记过 crawl-delay 钳制的 origin 列表。"""
    if metrics_path is None or not metrics_path.is_file():
        return []
    try:
        payload = safe_json_loads(metrics_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return []
    counters = payload.get("counters") if isinstance(payload, dict) else None
    if not isinstance(counters, list):
        return []
    origins: list[dict[str, Any]] = []
    for item in counters:
        if not isinstance(item, dict) or item.get("name") != CRAWL_DELAY_CLAMP_METRIC:
            continue
        labels = item.get("labels")
        labels = labels if isinstance(labels, dict) else {}
        origins.append({
            "origin": str(labels.get("origin", "")),
            "declared": str(labels.get("declared", "")),
            "effective": str(labels.get("effective", "")),
            "count": _as_int(item.get("value")),
        })
    return origins


def build_run_summary_card(
    summary: dict[str, Any] | None,
    *,
    log_stats: dict[str, int] | None = None,
) -> list[tuple[str, str]]:
    """返回**恰好四行** `(文案, 级别)`：拿到 / 漏了 / 被拒 / 节奏。

    `summary` 为 `None`（没有 `pipeline_summary.json`）时整卡降级：
    拿到一行退回 `log_stats`，其余三行明说读不到 —— 不编造 0。
    """
    stats = log_stats if isinstance(log_stats, dict) else {}
    card: list[tuple[str, str]] = []

    # ---- 拿到 ----
    if summary is None:
        records = _as_int(stats.get("records"))
        pages = _as_int(stats.get("pages"))
        if records or pages:
            card.append((f"{CARD_PREFIX} " + _("拿到：记录 {0} 条 · 页面 {1} 页（取自 worker 日志统计，未找到运行摘要文件）").format(
                records, pages), "info"))
        else:
            card.append((f"{CARD_PREFIX} " + _("拿到：读不到运行摘要（output/pipeline_summary.json 不存在），日志里也没有统计行"),
                         "warn"))
    else:
        records = _as_int(summary.get("records"))
        pages = _as_int(summary.get("responses")) or _as_int(summary.get("processed"))
        card.append((f"{CARD_PREFIX} " + _("拿到：记录 {0} 条 · 页面 {1} 页").format(records, pages),
                     "info"))

    # ---- 漏了 ----
    #
    # ★ 缺键与「真的是 0」必须分得开：失败路径落盘的 summary 没有 coverage 段，
    #   此时报「已知遗漏链接 0」是在**编造**一个用户会去相信的数字。
    coverage = summary.get("coverage") if isinstance(summary, dict) else None
    if summary is None:
        card.append((f"{CARD_PREFIX} " + _("漏了：读不到运行摘要，无法给出错误记录与遗漏链接数"), "warn"))
    elif not isinstance(coverage, dict):
        errors = _as_int(summary.get("errors"))
        card.append((
            f"{CARD_PREFIX} " + _("漏了：错误记录 {0} 条 · 遗漏链接与未完成请求读不到（本次运行未落覆盖统计）").format(
                errors),
            "warn",
        ))
    else:
        errors = _as_int(summary.get("errors"))
        gaps = _as_int(coverage.get("known_discovery_gaps"))
        pending = _as_int(coverage.get("workspace_unfinished_requests"))
        card.append((
            f"{CARD_PREFIX} " + _("漏了：错误记录 {0} 条 · 已知遗漏链接 {1} · 未完成请求 {2}").format(
                errors, gaps, pending),
            "warn" if (errors or gaps or pending) else "info",
        ))

    lost = failed_exporter_names(summary.get("export")) if isinstance(summary, dict) else []
    if lost:
        detail = _("未交付的导出器：{0}").format(", ".join(lost))
        card[-1] = (f"{card[-1][0]} · {detail}", "warn")

    # ---- 被拒 ----
    if summary is None:
        card.append((f"{CARD_PREFIX} " + _("被拒：读不到运行摘要，无法统计 robots / 范围 / 预算 / 凭据拦截"),
                     "warn"))
    else:
        audit = summary.get("egress_audit")
        audit = audit if isinstance(audit, dict) else {}
        raw_path = str(audit.get("path", "") or "")
        audit_counts, audit_total = audit_rejections(Path(raw_path) if raw_path else None)
        error_counts = error_center_rejections(summary)
        policy_total = sum(error_counts.values())
        parts = " / ".join(
            f"{_REJECTION_LABELS[key]} {audit_counts.get(key, 0) + error_counts.get(key, 0)}"
            for key, _ in _REJECTION_RULES
        )
        card.append((
            f"{CARD_PREFIX} " + _("被拒：{0}（出网审计拦截 {1} 条，错误记录中策略类 {2} 条）").format(
                parts, audit_total, policy_total),
            "warn" if (audit_total or policy_total) else "info",
        ))

    # ---- 节奏 ----
    #
    # ★ 同样的纪律：拿不到 metrics 就说「判断不了」，不报「没有钳制」——
    #   后者是一个用户会当成事实的断言，而它其实只是「我们没读到」。
    metrics = summary.get("metrics") if isinstance(summary, dict) else None
    metrics_path: Path | None = None
    if isinstance(metrics, dict) and str(metrics.get("json", "") or ""):
        metrics_path = Path(str(metrics["json"]))
    origins = clamped_origins(metrics_path)
    if origins:
        first = origins[0]
        origin = first["origin"] or _("未知站点")
        card.append((
            f"{CARD_PREFIX} " + _("节奏：{0} 个站点声明的 Crawl-delay 被上限钳制（{1}：声明 {2} 秒 → 生效 {3} 秒）").format(
                len(origins), origin, first["declared"], first["effective"]),
            "warn",
        ))
    elif summary is None:
        card.append((f"{CARD_PREFIX} " + _("节奏：读不到运行摘要，无法判断本轮是否被 Crawl-delay 钳制"), "warn"))
    elif metrics_path is None:
        card.append((f"{CARD_PREFIX} " + _("节奏：本次运行没有落指标文件，无法判断是否被 Crawl-delay 钳制"), "warn"))
    else:
        card.append((f"{CARD_PREFIX} " + _("节奏：本轮没有站点被 Crawl-delay 钳制"), "info"))

    return card
