from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..core.config import AppConfig, validate_config
from ..core.plugin_references import data_plugin_roles
from ..core.workspace_storage import DISK_SPACE_UNKNOWN, inspect_workspace_storage
from ..plugins.plugin_dependency_check import (
    active_plugin_dependency_issues,
    plugin_component_requirements,
)
from ..runtime.resource_profiles import profile_for
from ..security.security_audit import scan_config_file


@dataclass(frozen=True, slots=True)
class PreflightCheck:
    code: str
    status: str
    title: str
    message: str
    fix: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _check_chromium_asset(config: AppConfig) -> PreflightCheck | None:
    from ..core.capability_slots import playwright_chromium_asset
    from ..fetching.browser_launch import PLAYWRIGHT_CHROMIUM_CHANNEL, resolve_browser_runtime

    try:
        spec = resolve_browser_runtime(config)
    except (TypeError, ValueError):
        return None  # Invalid selections belong to configuration validation.
    if spec.driver_kind != "playwright" or spec.engine_family != "chromium" or (
        spec.executable_path or spec.channel != PLAYWRIGHT_CHROMIUM_CHANNEL
    ):
        return None
    state, revision = playwright_chromium_asset()
    if state == "unknown":
        status, message = "warning", "无法核实当前 Playwright 所需的 Chromium 构建，请检查本机运行环境。"
    elif state == "present":
        status, message = "ok", f"已找到 Chromium 构建 {revision} 的可执行文件，未启动浏览器。"
    else:
        problem = "已有构建与当前 Playwright 不匹配" if state == "mismatch" else "缺少可用的完整内核"
        status, message = "error", (
            f"{problem}。当前 Playwright 需要 Chromium 构建 {revision}；"
            "请检查 PLAYWRIGHT_BROWSERS_PATH 或在当前 Python 环境修复配套 Chromium 后重新预检。"
        )
    return PreflightCheck("browser_chromium_asset", status, "浏览器：Chromium 内核", message)


def _plugin_search_gap(config: AppConfig) -> str:
    from ..services.plugin_search_gap import plugin_search_gap

    return plugin_search_gap(config)


def _check_data_plugins(config: AppConfig) -> list[PreflightCheck]:
    required, optional_export = data_plugin_roles(config.raw, for_dispatch=True)
    # Pipeline builds transformers at construction. The framework paths bypass
    # normal extraction and export; streams choose a processor from each response.
    if config.source_kind in {"redis", "scrapy"}:
        required = tuple(role for role in required if role == "transformers")
        optional_export = False
    elif config.source_kind in {"websocket", "sse", "long_poll"}:
        required = tuple(role for role in required if not role.startswith("extract."))
    if not required and not optional_export:
        return []
    gap = _plugin_search_gap(config)
    uncertain: set[str] = set()
    # A template can replace an extraction rule for an individual input.
    if config.section("source").get("seed_template_overrides"):
        uncertain.update(role for role in required if role.startswith("extract."))
    checks: list[PreflightCheck] = []
    if gap:
        missing = [role for role in required if role not in uncertain]
        if missing:
            checks.append(PreflightCheck(
                "plugin_data_required", "error", "当前任务缺少必需插件来源",
                gap + "请核对这些必需步骤的本地插件配置：" + "、".join(missing) + "。",
            ))
        if optional_export:
            checks.append(PreflightCheck(
                "plugin_data_optional", "warning", "可选附加导出缺少插件来源",
                gap + "可选的 outputs.plugin_exporters 无法交付；请分别核对主导出与附加项回执。",
            ))
    else:
        uncertain.update(required)
        if optional_export:
            uncertain.add("outputs.plugin_exporters")
    if uncertain:
        checks.append(PreflightCheck(
            "plugin_data_unverified", "warning", "本地插件可用性未确认",
            "未核验这些步骤的实际插件提供者或加载结果：" + "、".join(sorted(uncertain))
            + "。本检查不联网确认最新撤销状态，正式运行仍须通过原有校验。",
        ))
    return checks


def _check_local_dependencies(config: AppConfig) -> PreflightCheck | None:
    from ..services.offline_dependency_resolution import resolve_local_dependencies

    try:
        report = resolve_local_dependencies(config)
    except Exception as exc:  # noqa: BLE001 - an unproved local check never grants use
        return PreflightCheck(
            "local_dependencies", "warning", "本地依赖解析",
            f"本地依赖解析未完成：{type(exc).__name__}；未访问市场。正式运行仍须通过原有校验。",
        )
    if not report["dependencies"]:
        return None
    marker = report["revocation_freshness"]
    tail = (
        " 撤销状态来自本机已保存目录（"
        + str(marker.get("catalog_generated_at") or "无缓存")
        + "），不声称知道离线期间新增的撤销。"
    )
    if report["blocking"]:
        rows = [d for d in report["dependencies"] if d["id"] in report["blocking"]]
        message = "；".join(f"{d['id']}: {d['status']} {d['detail']}" for d in rows) + "。" + tail
        return PreflightCheck("local_dependencies", "error", "本地依赖未就绪", message)
    if report["warnings"]:
        rows = [d for d in report["dependencies"] if d["id"] in report["warnings"]]
        message = "；".join(f"{d['id']}: {d['status']}" for d in rows) + "。" + tail
        return PreflightCheck("local_dependencies", "warning", "可选依赖缺失", message)
    ready = "、".join(f"{d['id']} {d['version']}" for d in report["dependencies"])
    times = [str(d["last_verified_at"]) for d in report["dependencies"] if d.get("last_verified_at")]
    message = f"本机解析就绪：{ready}。" + tail + ((" 上次验证：" + max(times)) if times else "")
    return PreflightCheck("local_dependencies", "ok", "本地依赖就绪", message)


def run_preflight(config: AppConfig) -> dict[str, Any]:
    checks: list[PreflightCheck] = []
    errors, warnings = validate_config(config)
    for index, message in enumerate(errors, 1):
        checks.append(PreflightCheck(f"config_error_{index}", "error", "配置错误", message))
    for index, message in enumerate(warnings, 1):
        checks.append(PreflightCheck(f"config_warning_{index}", "warning", "配置提醒", message))
    secret_scan = scan_config_file(config.path)
    for finding in secret_scan["findings"]:
        checks.append(
            PreflightCheck(
                f"plaintext_secret_{finding['line']}",
                "error",
                "明文凭据",
                f"配置第 {finding['line']} 行：{finding['message']}",
                {"action": "open_config", "line": finding["line"]},
            )
        )

    storage = inspect_workspace_storage(config.workspace)
    checks.append(PreflightCheck(
        "workspace_directory", "error" if storage.write_error else "ok", "工作区目录",
        storage.write_error or "工作区或可创建它的上级目录通过访问权限预检（未试写）。",
        {"action": "open_config"} if storage.write_error else None,
    ))
    if storage.free_bytes is None:
        checks.append(PreflightCheck("disk_space", "warning", "磁盘空间", DISK_SPACE_UNKNOWN))
    else:
        minimum_free = int(config.section("resources").get("minimum_free_disk_bytes", 536_870_912))
        disk_ok = storage.free_bytes >= minimum_free
        checks.append(PreflightCheck(
            "disk_space", "ok" if disk_ok else "error", "磁盘空间",
            f"可用 {storage.free_bytes / 1024 ** 3:.2f} GB；安全保留 {minimum_free / 1024 ** 3:.2f} GB",
            None if disk_ok else {"action": "open_folder", "path": str(storage.directory)},
        ))
    requirements = _required_dependencies(config, issues=checks)
    pdf_settings = config.section("processors").get("pdf", {})
    ocr_settings = {"component": pdf_settings.get("ocr_component"), "backend": pdf_settings.get("ocr_backend", "none")}
    if pdf_settings.get("enabled") and not pdf_settings.get("skip_ocr"):
        configured_project = str(pdf_settings.get("project_config", "")).strip()
        project_path = config.resolve(configured_project) if configured_project else config.workspace / "pdf/project.yaml"
        if project_path.is_file():
            try:
                from ..services.document_facade import document_project, load_pdf_config

                with document_project(config):
                    ocr_settings = dict(load_pdf_config(project_path).ocr)
            except Exception as exc:  # noqa: BLE001 - invalid existing PDF projects must not pass preflight
                checks.append(PreflightCheck("pdf_project", "error", "PDF项目配置", str(exc) or type(exc).__name__))
    component_name = ocr_settings.get("component") if pdf_settings.get("enabled") and not pdf_settings.get("skip_ocr") else None
    if pdf_settings.get("enabled") and not pdf_settings.get("skip_ocr"):
        from .pdf_integration import validate_local_ocr_device

        try:
            validate_local_ocr_device(ocr_settings)
        except ValueError as exc:
            checks.append(PreflightCheck("ocr_device", "error", "OCR设备请求", str(exc), {"action": "open_config"}))
    if component_name:
        try:
            from ..services.component_runtime import leased_ocr_runtime

            with leased_ocr_runtime(str(component_name), engine=str(ocr_settings.get("backend", "none")),
                                    market_root=config.root / "components") as runtime:
                checks.append(PreflightCheck("ocr_component", "ok", "OCR组件", f"受信版本 {runtime.version}，冻结运行仍须产物验收"))
        except Exception as exc:  # noqa: BLE001 - dependency/signature/platform failures must block before execution
            # This is a required runtime check, not a Python install request.
            # A project file can supply the name: never use a path or exception as a UI target.
            ident = str(component_name)
            checks.append(PreflightCheck(
                "ocr_component", "error", "OCR组件", str(exc) or type(exc).__name__,
                {"action": "review_component",
                 "component_id": ident if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", ident) else ""},
            ))
    for label, module, install_hint in requirements:
        available = importlib.util.find_spec(module) is not None
        message = "已安装" if available else f"未安装；{install_hint}"
        if available and module == "selenium":
            message = "已找到 Selenium Python 包；未启动浏览器或验证 WebDriver。"
        checks.append(
            PreflightCheck(
                f"dependency_{label}",
                "ok" if available else "error",
                f"依赖：{label}",
                message,
                # 原生依赖缺失 ⇒ error（阻断）+ 可安装。requirement 为 pip 需求串，
                # 供 GUI 的「下载并安装」按钮直接消费（决策三）。
                (
                    {
                        "action": "install",
                        "extra": install_hint,
                        "requirement": _install_requirement(label, install_hint),
                        "dependency_class": "native",
                    }
                    if not available
                    else None
                ),
            )
        )
        if available and module == "playwright" and config.source_kind == "browser":
            asset = _check_chromium_asset(config)
            if asset is not None:
                checks.append(asset)
    if not errors:
        checks.extend(_check_data_plugins(config))
    if not errors:
        local_dependencies = _check_local_dependencies(config)
        if local_dependencies is not None:
            checks.append(local_dependencies)
    # 插件声明依赖（#75 §D）：manifest 声明的是依赖**全集**，不等于本次配置一定都用到
    # （实测 playwright 只在 level 3 需要）⇒ 预检这里报 warning + 明确清单 + 安装选项。
    #
    # ★ 2026-12-05 口径更正：**预检是 warning，但加载路径是 fail-closed**。
    #   `plugin_loader` 会用 `plugin_dep_roots` 解析依赖根，缺依赖/逃逸即拒载
    #   （契约 2 子进程 `-I -S` 启动、不含 site-packages，缺依赖必然半途 ImportError）。
    #   预检不把 `ok` 判红，是因为预检跑在加载之前、且用户可以先装依赖再启动；
    #   但文案必须说清「不装就跑不起来」，不能让人以为是可选提示。
    for issue in active_plugin_dependency_issues(config):
        plugin_id, candidates, install_hint = issue.plugin_id, issue.candidates, issue.hint
        checks.append(
            PreflightCheck(
                f"plugin_dependency_{plugin_id}_{candidates[0]}",
                "warning",
                f"插件依赖：{plugin_id}",
                f"声明的依赖不满足：{install_hint}；契约 2 插件在加载期会拒绝运行。",
                {
                    "action": "install",
                    "extra": install_hint,
                    "requirement": issue.requirement,
                    "dependency_class": "plugin",
                    "plugin_id": plugin_id,
                } if issue.requirement else None,
            )
        )
    # ★ 2026-11-27：插件声明的**组件能力**需求（`requires_components`）也要预检。
    #
    #   此前 `component_capability.install_hint()` 写好了却**零调用方** ——
    #   用户装了插件、没装组件，只会在运行期撞 `ModuleNotFoundError`。
    #   与「插件依赖」同理：报 warning + 明确装哪个组件，**不阻断**运行
    #   （组件可能让用户在市场里现装，不该把能跑的 run 挡在门外）。
    # A configured plug-in directory may also be the default install root.
    for plugin_id, missing, hint in dict.fromkeys(plugin_component_requirements(config)):
        checks.append(
            PreflightCheck(
                f"plugin_component_{plugin_id}",
                "warning",
                f"插件所需组件：{plugin_id}",
                f"缺少 {len(missing)} 项组件能力（{'、'.join(missing)}）；{hint}",
                {
                    "action": "install_component",
                    "plugin_id": plugin_id,
                    "missing_capabilities": list(missing),
                    "dependency_class": "plugin_component",
                },
            )
        )
    concurrency = int(config.section("crawl").get("concurrency", 4))
    delay = float(config.section("http").get("delay_seconds", 1.0))
    if concurrency > 8 and delay < 0.25:
        checks.append(
            PreflightCheck(
                "aggressive_rate",
                "warning",
                "访问速度偏高",
                "高并发和低延迟同时启用，容易触发限流并占满笔记本资源。",
                {"action": "patch_config", "patch": {"crawl.concurrency": 4, "http.delay_seconds": 1.0}},
            )
        )
    profile = profile_for(config)
    maximum_pages = int(config.section("crawl").get("max_pages", 100))
    estimated_seconds = maximum_pages * max(delay, 0.2) / max(1, min(concurrency, profile.concurrency_cap))
    estimate = {
        "maximum_pages": maximum_pages,
        "resource_profile": profile.to_dict(),
        "estimated_minimum_seconds": round(estimated_seconds, 1),
        "estimated_raw_storage_mb": round(maximum_pages * 0.75, 1),
        "sample_pages_recommended": min(3, maximum_pages),
    }
    error_count = sum(item.status == "error" for item in checks)
    warning_count = sum(item.status == "warning" for item in checks)
    return {
        "ok": error_count == 0,
        "checks": [item.to_dict() for item in checks],
        "errors": error_count,
        "warnings": warning_count,
        "estimate": estimate,
    }


def run_sample(
    config: AppConfig, *, pages: int = 3, should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run a disposable read-only trial, returning only bounded redacted observations.

    ``should_stop`` lets a caller stop at the pipeline's checkpoints without
    touching the formal workspace. Exceeding the trial runtime cap is reported
    as a distinct ``timed_out`` decision, never as a successful empty result.
    """
    from ..core.file_lock import file_lock
    from ..core.runtime_paths import portable_data_root
    from ..core.utils import atomic_write
    from ..pipeline import Pipeline
    from ..services.component_manager import ComponentManager
    from ..templates.capture import trial_reference
    from ..templates.evidence import requires_formal_trial
    from .plan_compiler import compile_task_plan, read_execution_plan
    from .plan_execution import read_executed_nodes
    from .task_ir import TaskIR
    from .trial import assess_trial, record_candidate, trial_config, trial_feedback

    requires_formal_trial(config.raw)  # Check original endpoint before any sample I/O.
    plan = compile_task_plan(TaskIR.from_config(config.raw))
    if plan.conflicts:
        raise ValueError("、".join(plan.conflicts))
    config.workspace.mkdir(parents=True, exist_ok=True)
    component_root = portable_data_root() / ".omnicrawler/components"
    reference_path = config.workspace / "preflight_acceptance.json"
    output = config.workspace / "preflight_sample.json"
    # Invalidate before executing. A failed attempt cannot leave an earlier green
    # trial usable. Keep the proof and the report from interleaving across clients.
    with file_lock(config.workspace / ".trial.lock", timeout=0, busy_message="本工作区已有试跑正在进行"):
        atomic_write(reference_path, b'{"decision":"pending"}')
        components = ComponentManager(component_root).list() if component_root.is_dir() else []
        with tempfile.TemporaryDirectory(prefix=".trial-", dir=config.workspace) as scratch:
            isolated = trial_config(config, Path(scratch), pages)
            limit = isolated.section("crawl")["max_pages"]
            runtime_caps = [float(value) for section in ("resources", "egress")
                            for value in [isolated.section(section).get("maximum_runtime_seconds")]
                            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0]
            runtime_limit = min(runtime_caps, default=0.0)
            timeout_observed = False
            started = time.monotonic()
            with Pipeline(isolated) as pipeline:
                result = pipeline.run(max_pages=limit, should_stop=should_stop)
                run_id = result.get("run_id", "")
                checkpoint = getattr(pipeline.state, "checkpoint", None)
                setup = checkpoint(run_id, "setup", "setup") if callable(checkpoint) and run_id else None
                observed = read_execution_plan(setup["payload"].get("execution_plan")) if isinstance(setup, dict) else {}
                if observed.get("nodes") and run_id:
                    observed["executed_nodes"] = read_executed_nodes(
                        pipeline.state.conn, run_id, observed.get("plan_hash"),
                    )
                samples = [dict(row) for row in pipeline.state.conn.execute(
                    "SELECT request_fingerprint, content_sha256, fetched_at FROM responses WHERE run_id=? ORDER BY id",
                    (run_id,))]
                feedback = (trial_feedback(config, pipeline.state, run_id)
                            if result.get("records") and hasattr(pipeline.state, "rows") else {"preview": []})
                if run_id:
                    # Prefer the observed runtime error over a wall-clock guess; a
                    # timeout can leave a partial result while still being decisive.
                    try:
                        messages = pipeline.state.conn.execute(
                            "SELECT message FROM errors WHERE run_id=? ORDER BY id DESC LIMIT 32", (run_id,)
                        )
                        for (message,) in messages:
                            text = str(message or "")
                            if "Maximum runtime reached" in text or "网络运行时间预算已用尽" in text:
                                timeout_observed = True
                                break
                    except sqlite3.OperationalError:
                        pass  # A minimal test/runtime state may not keep the errors table.
        after = ComponentManager(component_root).list() if component_root.is_dir() else []
        consistent = sorted((item["name"], item["version"]) for item in components) == sorted(
            (item["name"], item["version"]) for item in after)
        decision = assess_trial(config, result, samples, consistent, coverage=feedback.get("field_coverage"))
        elapsed = time.monotonic() - started
        if (decision not in {"matched", "confirmed_empty", "cancelled"}
                and (timeout_observed or (runtime_limit > 0 and elapsed >= runtime_limit - 0.05))):
            # The pipeline records a runtime stop as failed/incomplete. Keep it
            # separate from an ordinary failure so callers can preserve the
            # previous accepted preview and report the real reason.
            decision = "timed_out"
            result["status"] = "timed_out"
        ok = decision in {"matched", "confirmed_empty"}
        result.update(decision=decision, accepted=ok, limit=limit, scope="read_only_extraction",
                      excluded=["login", "external_storage", "notifications", "plugins", "ai", "attachments", "pdf", "exports"])
        reference = trial_reference(config, result, samples, components, components_consistent=consistent)
        reference.update(decision=decision, plan_hash=plan.plan_hash, limit=limit)
        if observed and observed["mode"] == "read_only_trial":
            observed["formal_plan_hash"] = plan.plan_hash
            result["sample_execution"] = reference["sample_execution"] = observed
        report = json.dumps(result, ensure_ascii=False, indent=2, default=str).encode()
        proof = json.dumps(reference, ensure_ascii=False, indent=2).encode()
        atomic_write(output, report)
        atomic_write(reference_path, proof)
        comparison = record_candidate(config, reference, report, proof)
    return {"ok": ok, "sample": {**result, **feedback}, "plan_hash": plan.plan_hash, **comparison,
            "report": str(output), "acceptance_reference": str(reference_path)}


def _install_requirement(label: str, install_hint: str) -> str:
    """把预检项转成可直接交给 pip 的**需求串**（决策三的安装按钮消费）。

    优先从 ``install_hint`` 里解析（``pip install PyYAML`` → ``PyYAML``；
    ``pip install omnicrawler-platform[pdf]`` → 该 extra 形式原样保留）；
    解析不出时退化为探测名（调用方只把它当作 best-effort 需求）。
    """
    match = re.search(r"pip\s+install\s+(.+)$", install_hint or "")
    if match:
        return match.group(1).strip()
    return label


def _required_dependencies(
    config: AppConfig, *, issues: list[PreflightCheck] | None = None,
) -> list[tuple[str, str, str]]:
    result = [("PyYAML", "yaml", "pip install PyYAML")]
    if config.source_kind == "browser":
        from ..fetching.browser_launch import resolve_browser_runtime

        # The selected provider can override the legacy engine. An optional
        # fallback renderer cannot replace the primary driver's Python package.
        try:
            driver = resolve_browser_runtime(config).driver_kind
        except (TypeError, ValueError):
            if issues is None:
                raise
            issues.append(PreflightCheck(
                "browser_runtime", "error", "浏览器运行配置",
                "无法确定浏览器运行方式；请核对引擎、内核、提供方和启动配置。", {"action": "open_config"},
            ))
        else:
            if driver == "selenium":
                result.append(("Selenium", "selenium", "pip install omnicrawler-platform[selenium]"))
            else:
                result.append(("Playwright", "playwright", "pip install omnicrawler-platform[browser]"))
    if config.section("processors").get("pdf", {}).get("enabled"):
        result.extend(
            [
                # Phase 0：PyMuPDF → pdfplumber/pypdf/reportlab（探测名取 pdfplumber）
                ("pdfplumber", "pdfplumber", "pip install omnicrawler-platform[pdf]"),
                ("openpyxl", "openpyxl", "pip install omnicrawler-platform[pdf]"),
            ]
        )
    return result
