"""CLI 命令分发注册表 — 把命令名映射到处理函数（单一分发表）。

``cli._main`` 只负责参数定义、日志与错误边界；全部子命令的执行逻辑
集中注册在本模块（命令名、参数、输出与退出码与 _main 中定义的解析器一一对应）。

## 重模块一律**用到时**才导入（2026-11-27）

实测（全新解释器，best of 5）：

| import | 累计耗时 | 本模块里的真实需求 |
|---|---|---|
| baseline（空）| 38 ms | — |
| `core.config` | 157 ms | **必需**：`load_config` 在十几个 handler 里都要用 |
| `pipeline` | 418 ms | 只有 `reprocess` 一条命令用 `Pipeline`（1 处）|
| `state` | 165 ms | 4 处用 `StateStore` |

`pipeline` / `state` 挂在模块顶端 ⇒ **每条 CLI 命令**都付这约 260 ms，
而真正需要的只有 5 个调用点。`omnicrawler status`（525 ms）里有**一半**
是这两个没人用的 import。

★ `core.config` 保留在顶端：把它也惰性化只会让每个 handler 各写一遍 import，
  收益远小于代价。**惰性化要按「少数调用点 vs 多数调用点」判断，不是一律惰性。**
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ..commands import capsule as cmd_capsule
from ..commands import components as cmd_components
from ..commands import field as cmd_field
from ..commands import init_project as cmd_init
from ..commands import plan as cmd_plan
from ..commands import queue as cmd_queue
from ..commands import recovery as cmd_recovery
from ..commands import run_status as cmd_status
from ..commands import run_task as cmd_run
from ..commands import schedule as cmd_schedule
from ..commands import search as cmd_search
from ..commands import security as cmd_security
from ..commands import task as cmd_task
from ..commands import template as cmd_template
from ..commands import transform as cmd_transform
from ..commands import worker as cmd_worker
from ..commands import workspace as cmd_workspace
from ..core.config import load_config, validate_config
from ..core.migrations import migrate_file
from ..plugins.plugins import TrustPromptResult, set_default_trust_prompter
from ..services.doctor import run_doctor
from ..services.retention import apply_retention, plan_retention, serialize_plan
from ..services.server import serve
from ._json_envelope import command_exit, reason_from_exception_chain

Handler = Callable[[argparse.Namespace], None]
_registry: dict[str, Handler] = {}


def _cli_trust_prompter(plugin_id: str, username: str, fingerprint: str) -> TrustPromptResult:
    """CLI 信任询问：仅 TTY 交互环境才询问，脚本/管道环境直接拒绝。"""
    if not sys.stdin.isatty():
        return TrustPromptResult.REJECT
    print(
        f"\n插件 {plugin_id} 的作者 {username}（指纹 {fingerprint}）不在本地信任列表。",
        file=sys.stderr,
    )
    print("1) 信任并加载（加入信任列表，以后自动信任该作者）", file=sys.stderr)
    print("2) 仅本次加载（不加入信任列表）", file=sys.stderr)
    print("3) 拒绝加载 [默认]", file=sys.stderr)
    try:
        choice = input("请选择 [1/2/3]: ").strip()
    except (EOFError, KeyboardInterrupt):
        return TrustPromptResult.REJECT
    if choice == "1":
        return TrustPromptResult.TRUST_AND_LOAD
    if choice == "2":
        return TrustPromptResult.LOAD_ONCE
    return TrustPromptResult.REJECT


set_default_trust_prompter(_cli_trust_prompter)


def _register(name: str) -> Callable[[Handler], Handler]:
    def _wrap(fn: Handler) -> Handler:
        _registry[name] = fn
        return fn

    return _wrap


def lookup(name: str) -> Handler | None:
    return _registry.get(name)


def _json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


# ── Simple commands (no config needed) ──────────────────────────


@_register("repair")
def _run_repair(args: argparse.Namespace) -> None:
    from ..services.repair_workflow import execute

    _json(execute(args.action, config_path=Path(args.config),
                  evidence=Path(args.evidence) if args.evidence else None,
                  candidate_path=Path(args.candidate) if args.candidate else None,
                  generate=args.generate, max_rounds=args.max_rounds,
                  preview_path=Path(args.from_preview) if args.from_preview else None,
                  candidate_id=args.candidate_id, deadline_annotation=args.review_deadline))


@_register("xml-review")
def _run_xml_review(args: argparse.Namespace) -> None:
    """Model-free CLI replay of persisted four-intent XML review operations."""
    from ..services.document_facade import xml_review_components
    from ..state import StateStore

    ledger_cls, workbench_cls, read_version = xml_review_components()

    old_path, new_path = Path(args.old_xml), Path(args.new_xml)
    db_path = Path(args.db)
    with StateStore(db_path) as state:
        ledger = ledger_cls(state)
        if args.action == "revoke":
            wb = workbench_cls(ledger, read_version(old_path), read_version(new_path))
            wb.revoke(event_id=args.op_id or f"cli-revoke:{len(ledger.events(wb.project))}",
                      target_op=args.target_op, actor=args.actor, reason=args.reason)
        elif args.action == "export":
            if not args.output:
                raise ValueError("xml-review export requires --output")
            wb = workbench_cls(ledger, read_version(old_path), read_version(new_path), activate=False)
            exported = wb.write_effective_xml(Path(args.output))
            _json({"ok": True, "action": "export", "exported": exported,
                   "cells": [{"record_id": c.record_id, "field": c.field, "value": c.value,
                              "state": c.state} for c in wb.cells()]})
            return
        elif args.action == "show":
            wb = workbench_cls(ledger, read_version(old_path), read_version(new_path), activate=False)
        else:
            if not args.record_id or not args.field:
                raise ValueError("xml-review intent requires --record-id and --field")
            wb = workbench_cls(ledger, read_version(old_path), read_version(new_path))
            targets = tuple(args.targets)
            if args.action == "batch" and not targets:
                raise ValueError("xml-review batch requires frozen --targets")
            wb.propose(op_id=args.op_id or f"cli:{args.action}:{len(ledger.events(wb.project))}",
                       kind=args.action, record_id=args.record_id, field=args.field,
                       value=args.value, actor=args.actor, reason=args.reason, targets=targets)
        _json({"ok": True, "action": args.action, "project": wb.project,
               "old_version": wb.old.version, "new_version": wb.new.version,
               "changed": [dict(item) for item in wb.diff["changed"]],
               "withdrawn": list(wb.diff["withdrawn"]),
               "cells": [{"record_id": c.record_id, "field": c.field, "value": c.value,
                          "state": c.state} for c in wb.cells()]})


@_register("analyze-archive")
def _run_archive_analysis(args: argparse.Namespace) -> None:
    from ..services.archive_analysis import execute

    _json(execute(Path(args.manifest), Path(args.output),
                  config_path=Path(args.ai_config) if args.ai_config else None, use_ai=args.ai))


@_register("pdf")
def _run_pdf_command(args: argparse.Namespace) -> None:
    """PDF 子命令：把参数原样转发给 PDF 子系统。

    转发而不是复制选项定义——复制就是第二个真源，必然与 pdfx 漂移。
    """
    from ._main import _dispatch_pdf

    extra = list(getattr(args, "pdf_args", None) or [])
    if getattr(args, "pdf_help", False):
        extra = ["--help", *extra]
    if not extra:
        extra = ["--help"]
    _dispatch_pdf(["pdf", *extra])


@_register("workbench")
def _run_workbench(args: argparse.Namespace) -> None:
    from ..services.workbench import main as workbench_main

    # 显式传空：工作台自己解析参数，不能让它读到 `omnicrawler` 的 argv
    # （否则 `omnicrawler workbench` 会被当成「未知参数」）。
    raise SystemExit(workbench_main([]))


@_register("field-suggest")
def _run_field_suggest(args: argparse.Namespace) -> None:
    _json(cmd_field.execute_field_suggest(
        args.html, output=args.output or "", limit=args.limit,
    ))


@_register("record-actions")
def _run_record_actions(args: argparse.Namespace) -> None:
    _json(
        cmd_field.execute_record_actions(
            args.url, args.output, timeout=args.timeout,
            save_session=not getattr(args, "no_save_session", False),
        )
    )


@_register("api-discover")
def _run_api_discover(args: argparse.Namespace) -> None:
    _json(cmd_field.execute_api_discover(args.input, args.output))


@_register("init")
def _run_init(args: argparse.Namespace) -> None:
    _json(cmd_init.execute(args.template, args.output, args.name))


@_register("wizard")
def _run_wizard(args: argparse.Namespace) -> None:
    from ._main import _wizard

    _wizard(Path(args.output))


@_register("plugins")
def _run_plugins(args: argparse.Namespace) -> None:
    command = getattr(args, "plugins_command", None)
    if command == "catalogs":
        # #77 Phase 1：多索引的增删查（每源独立验签；写回会重排 YAML，命令内会明示）
        from ..commands.plugins_catalog import (
            catalogs_add,
            catalogs_list,
            catalogs_remove,
        )

        config_path = getattr(args, "config", None)
        if not config_path:
            print("需要 --config/-c 指定配置文件")
            return
        action = getattr(args, "catalogs_action", None) or "list"
        url = str(getattr(args, "catalogs_url", None) or "").strip()
        if action == "list":
            payload, _code = catalogs_list(config_path=config_path)
        elif action == "add":
            payload, _code = catalogs_add(
                config_path=config_path,
                url=url,
                kind=str(getattr(args, "catalog_kind", "community")),
                trust=str(getattr(args, "catalog_trust", "") or ""),
                priority=int(getattr(args, "catalog_priority", 100)),
            )
        else:
            payload, _code = catalogs_remove(config_path=config_path, url=url)
        if str(getattr(args, "format", "text") or "text").lower() == "json":
            _json(payload)
        else:
            marker = "[OK]" if payload.get("status") == "ok" else "[FAIL]"
            print(f"{marker} {payload.get('detail', '')}")
            for source in payload.get("sources") or []:
                implicit = "（隐式官方源）" if source.get("implicit") else ""
                print(
                    f"  - {source.get('url', '')}  kind={source.get('kind', '')}"
                    f"  trust={source.get('trust', '')}  priority={source.get('priority', '')}"
                    f"  enabled={source.get('enabled', '')}{implicit}"
                )
        return
    if command == "scaffold-contract2":
        # Phase 3（P1 第 67 轮）：新建契约 2 工程骨架（非原地改造）
        from pathlib import Path as _ScaffoldPath

        from ..plugins.plugin_sdk import scaffold_contract2

        plugin_id = getattr(args, "plugin_id", None)
        if not plugin_id:
            _json({"ok": False, "error": "scaffold-contract2 需要 --plugin-id <id>"})
            raise SystemExit(2) from command_exit(reason="config_invalid")
        display_name = getattr(args, "display_name", None) or ""
        output_dir = _ScaffoldPath(getattr(args, "output_dir", "."))
        try:
            root = scaffold_contract2(
                output_dir, plugin_id, display_name=display_name
            )
        except (ValueError, FileExistsError) as exc:
            _json({"ok": False, "error": str(exc)})
            raise SystemExit(2) from command_exit(reason="config_invalid")
        _json({
            "ok": True,
            "plugin_dir": str(root),
            # ★ W3.5（2026-09-16，按 AUTHOR_GUIDE.md 实测）：工程生成在 `<output-dir>/<plugin-id>/`，
            #   而此前这里直接给 `--local .` ⇒ 与自己的 `plugin_dir` 字段**互相矛盾**：作者照抄
            #   就会审到**父目录**（只因 audit 会递归才发现得了，属于碰巧能用）。补一步 `cd` 后，
            #   提示与指南第 3 步的命令序列一字不差地对齐。
            "next": [
                f"cd {root}",
                "omnicrawler plugins audit --local .",
                "pytest -m plugin_contract",
            ],
        })
        raise SystemExit(0)
    review_target = getattr(args, "review", None)
    if review_target:
        # Phase 3（Q4/G3）：审核辅助分析（AI 增强审核员，纯静态证据非门禁）
        from pathlib import Path as _ReviewPath

        from ..plugins.plugin_review import review_analyze

        try:
            analysis = review_analyze(_ReviewPath(review_target))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            _json({"ok": False, "error": f"分析失败: {exc}"})
            raise SystemExit(2) from command_exit(reason="config_invalid")
        _json({"ok": True, "analysis": analysis.to_dict()})
        raise SystemExit(0)
    if command == "audit":
        # Phase 2a（B5/H4）：--report 优先生成脱敏环境诊断报告
        if getattr(args, "report", False):
            from ..plugins.plugin_audit import generate_environment_report

            report = generate_environment_report()
            # P2-2：默认仍是文本（人读）；`--format json` 时 stdout 才是纯 JSON。
            if str(getattr(args, "format", "text") or "text").lower() == "json":
                _json({"ok": True, "report": report})
            else:
                print(report)
            raise SystemExit(0)
        # Phase 2b（H4 第 66 轮④）：--export-egress 导出共现事件 JSONL（SIEM）
        egress_export = getattr(args, "export_egress", None)
        if egress_export:
            from pathlib import Path as _ExportPath

            from ..plugins.plugin_audit import export_egress_cooccurrence
            from ..state.state_store import StateStore

            config = load_config(args.config) if args.config else None
            if config is None:
                _json({"ok": False, "error": "--export-egress 需要 --config 指向工作区配置"})
                raise SystemExit(2) from command_exit(reason="config_invalid")
            state = StateStore(config.workspace / "state.sqlite3")
            count = export_egress_cooccurrence(state, _ExportPath(egress_export))
            _json({"ok": True, "exported": count, "file": egress_export})
            raise SystemExit(0)
        # Phase 1（B5）：本地插件自检——许可+凭据，与 CI 门 2 同逻辑
        from pathlib import Path as _Path

        from ..plugins.plugin_audit import audit_local_directory

        local = getattr(args, "local", None)
        if not local:
            _json({"ok": False, "error": "plugins audit 需要 --local <dir> 指定插件目录"})
            raise SystemExit(2) from command_exit(reason="config_invalid")
        results = audit_local_directory(_Path(local))
        if not results:
            _json({"ok": False, "error": f"未在 {local} 找到插件（需含 plugin.py 的目录）"})
            raise SystemExit(2) from command_exit(reason="config_invalid")
        # ★ 2026-11-28：`probe_sandbox_backend()` 此前**零调用方**。
        #
        #   它做的是「真的 spawn 一次子进程跑 system.info 往返」—— 比
        #   `probe_os_sandbox()`（只查平台能力）更接近用户实际会遇到的事：
        #   OS 层看起来支持、但宿主 exe 缺失或往返失败时，插件**一个都装不起来**。
        #   `plugins audit` 是用户排查「为什么插件跑不了」的第一入口，
        #   它应该连这条也验一遍。
        #
        #   作为 **warning** 而不是 error：沙箱不可用不表示插件本身有问题
        #   （可能是便携包缺件），把它判 error 会让 `audit` 对着一堆好插件报红。
        from ..plugins.plugin_audit import probe_sandbox_backend

        sandbox = probe_sandbox_backend()
        sandbox_ok = bool(sandbox.get("ok"))
        # ★ 2026-11-29：H1 安全指标此前**零出口** —— ``SecurityMetrics`` 有完整
        #   实现与 7 条单测，但没有任何生产代码实例化它，``isolation_ratio()``
        #   恒为 None。这里把本次进程的计数快照挂到 audit 输出上：它正是
        #   「为什么插件没被隔离」的第一个可查事实。
        from ..plugins.security_metrics import metrics as _security_metrics

        payload = {
            "ok": all(r.ok for r in results) and sandbox_ok,
            "audited": [r.to_dict() for r in results],
            "sandbox": sandbox,
            "security_metrics": _security_metrics().snapshot(),
            "isolation_ratio": _security_metrics().isolation_ratio(),
        }
        _json(payload)
        raise SystemExit(0 if payload["ok"] else 1) from command_exit(reason="plugin_invalid")
    from ..pipeline import build_registry  # 惰性：见文件头说明

    config = load_config(args.config) if args.config else None
    _json(build_registry(config).describe())


@_register("tutorial")
def _run_tutorial(args: argparse.Namespace) -> None:
    """10 步上手教程（`TUTORIAL_STEPS` 自此有了**真实出口**）。

    ★ 2026-11-28：`services/offline_demo.py` 里那 10 步教程、`get_tutorial_map()`、
      `get_tutorial_step()`、`create_tutorial_workspace()` 全部**零调用方** ——
      写得很完整（每步有标题/描述/你要做什么/会发生什么/一条要点），
      但用户在 GUI 与 CLI 里都看不到，也没法生成对应练习工作区。

      这条命令把三件事接到用户面前：

      - 不传 `--step`：列出 10 步（分类、是否需要网络）；
      - `--step N`：打印该步的完整说明；
      - `--workspace <dir>`：真的生成一份离线练习工作区（无网络也能跑通）。

    `--workspace` 单独给（不强制配 `--step`）是因为「我要先看到东西」比
    「先读十步」更像新手的第一个动作。
    """
    from ..services.offline_demo import (
        create_tutorial_workspace,
        get_tutorial_map,
        get_tutorial_step,
    )

    step_number = int(getattr(args, "step", 0) or 0)
    workspace = str(getattr(args, "workspace", "") or "").strip()

    if workspace:
        target = Path(workspace).expanduser().resolve()
        created = create_tutorial_workspace(
            target, step_number if step_number else 1,
        )
        if created is None:
            _json({"ok": False, "error": f"没有第 {step_number} 步（范围 1-10）"})
            raise SystemExit(2) from command_exit(reason="config_invalid")
        _json({
            "ok": True,
            "workspace": str(target),
            "config": str(target / "offline-demo.yaml"),
            "step": step_number or 1,
            "next": f"omnicrawler validate -c {target / "offline-demo.yaml"}",
        })
        raise SystemExit(0)

    if not step_number:
        _json(get_tutorial_map())
        raise SystemExit(0)

    step = get_tutorial_step(step_number)
    if step is None:
        _json({"ok": False, "error": f"没有第 {step_number} 步（范围 1-10）"})
        raise SystemExit(2) from command_exit(reason="config_invalid")
    _json({
        "number": step.number,
        "title": step.title,
        "description": step.description,
        "what_you_do": step.what_you_do,
        "what_happens": step.what_happens,
        "key_takeaway": step.key_takeaway,
        "category": step.category,
        "requires_network": step.requires_network,
    })
    raise SystemExit(0)


@_register("templates")
def _run_templates(args: argparse.Namespace) -> None:
    if args.templates_command == "catalog-inventory":
        from ..services.scenario_snapshot import template_catalog_inventory

        _json(template_catalog_inventory(args.snapshot))
        return
    if args.templates_command == "scenario-preview":
        from ..services.scenario_preview import preview_scenario

        _json(preview_scenario(args.snapshot, args.package))
        return
    if args.templates_command == "install":
        from ..commands.template_market_install import install_template

        _json(install_template(args.template_id, config_path=args.config or "",
                               catalog=args.catalog, version=args.expect_version))
        return
    if args.templates_command == "run-local-verified":
        from ..core.utils import parse_key_values
        from ..services.verified_template_launch import run_local_verified_template

        result = run_local_verified_template(
            args.template_id, catalog_dir=Path(args.catalog), version=args.expect_version,
            parameters=parse_key_values(args.set, "="), target=Path(args.output),
        )
        _json(result)
        if result.get("status") not in {"succeeded", "success"}:
            raise SystemExit(1) from command_exit(reason="internal_error")
        return
    examples = getattr(args, "example_rows", None)
    held = getattr(args, "holdout_rows", None)
    if examples is not None or held is not None:
        if (getattr(args, "_ambiguous_fixture", False)
                or not examples or len(examples) != 1 or not examples[0] or args.url and args.url_option
                or held is not None and (len(held) != 1 or not held[0])):
            raise ValueError("请仅给一份 --example-rows、至多一份 --holdout-rows 和一个来源 URL")
    result = cmd_template.execute(
        args.templates_command,
        query=getattr(args, 'query', ''), category=getattr(args, 'category', ''),
        tags=getattr(args, 'tag', None) or [], capabilities=getattr(args, 'capability', None) or [],
        url=getattr(args, 'url_option', '') or getattr(args, 'url', ''),
        headers=getattr(args, 'header', None) or [],
        body_file=getattr(args, 'body_file', ''), json_file=getattr(args, 'json_file', ''),
        limit=getattr(args, 'limit', 5),
        template_id=getattr(args, 'template_id', ''), sets=getattr(args, 'set', None) or [],
        output=getattr(args, 'output', ''), force=getattr(args, 'force', False),
        include_legacy=getattr(args, 'include_legacy', False),
        pack=getattr(args, 'pack', ''), overwrite=getattr(args, 'overwrite', False),
        target=getattr(args, 'target', ''),
        timeout=getattr(args, 'timeout', 20.0),
        before=getattr(args, 'before', ''), after=getattr(args, 'after', ''),
        base=getattr(args, 'base', ''), user=getattr(args, 'user', ''), update=getattr(args, 'update', ''),
        config=getattr(args, 'config', ''), acceptance=getattr(args, 'acceptance', ''),
        parameter_file=getattr(args, 'parameters', ''), run_id=getattr(args, 'run_id', ''),
        expected=getattr(args, 'expected', ''),
        example_rows=examples[0] if examples else '', holdout_rows=held[0] if held else '',
        request=getattr(args, 'request', ''), draft_out=getattr(args, 'draft_out', ''),
        name=getattr(args, 'name', ''), workspace=getattr(args, 'workspace', ''),
        candidate=getattr(args, 'candidate', ''),
    )
    if isinstance(result, dict) and result.get("ok") is False:
        _json(result)
        raise SystemExit(1)
    _json(result)
    if args.templates_command == "validate":
        raise SystemExit(0 if result.get("ok") else 1)


@_register("schedule")
def _run_schedule(args: argparse.Namespace) -> None:
    _json(cmd_schedule.execute(
        args.schedule_command,
        database=getattr(args, 'database', ''),
        name=getattr(args, 'name', ''), config_path=getattr(args, 'config', ''),
        every_seconds=getattr(args, 'every_seconds', 0),
        require_ac=getattr(args, 'require_ac', False), require_network=getattr(args, 'require_network', False),
        minimum_battery=getattr(args, 'minimum_battery', None),
        limit=getattr(args, 'limit', 1),
    ))


@_register("migrate")
def _run_migrate(args: argparse.Namespace) -> None:
    target, notes = migrate_file(Path(args.config), Path(args.output), overwrite=args.force)
    _json({"created": str(target), "notes": notes, "rollback": "保留原配置并重新指向原文件"})


@_register("capabilities")
def _run_capabilities(args: argparse.Namespace) -> None:
    from ..core.capabilities import capability_report, runtime_self_test

    report = capability_report(
        verify_imports=args.verify_imports or args.self_test,
        portable_paths=args.portable_paths,
        mode=args.mode,
        require_features=args.require,
    )
    if args.self_test:
        report["self_test"] = runtime_self_test()
        report["ok"] = report["ok"] and report["self_test"]["ok"]
    _json(report)
    raise SystemExit(0 if report["ok"] else 1)


@_register("runtime-verify")
def _run_runtime_verify(args: argparse.Namespace) -> None:
    from ..core.runtime_manifest import verify_runtime_manifest

    report = verify_runtime_manifest(Path(args.root))
    _json(report)
    raise SystemExit(0 if report["ok"] else 1) from command_exit(reason="runtime_integrity")


@_register("import-easyspider")
def _run_import_easyspider(args: argparse.Namespace) -> None:
    from ..sources.easyspider_bridge import EasySpiderImporter, import_easyspider
    if getattr(args, "ir", False):
        # S2.5.23：--ir 输出 Task IR JSON，不再静默 no-op
        import json as _json
        from pathlib import Path as _Path

        ir = EasySpiderImporter(args.json).to_task_ir()
        output = _json.dumps(ir, ensure_ascii=False, indent=2)
        if args.output:
            _Path(args.output).write_text(output, encoding="utf-8")
        else:
            print(output)
        return
    config = import_easyspider(args.json, output_path=args.output)
    if not args.output:
        # P2-2：默认仍是 YAML（既有行为不变），但形态可显式选择，避免被当作 JSON 解析。
        if str(getattr(args, "format", "yaml") or "yaml").lower() == "json":
            print(_json.dumps(config, ensure_ascii=False, indent=2))
        else:
            import yaml as _yaml
            print(_yaml.dump(config, allow_unicode=True, default_flow_style=False, sort_keys=False))


@_register("visual-select")
def _run_visual_select(args: argparse.Namespace) -> None:
    import sys as _sys

    from ..visual_selector.server import main as vs_main
    _saved = _sys.argv[:]
    try:
        _sys.argv = ["visual-select"]
        if hasattr(args, "port"):
            _sys.argv.extend(["--port", str(args.port)])
        if hasattr(args, "output") and args.output:
            _sys.argv.extend(["--output", str(args.output)])
        vs_main()
    finally:
        _sys.argv = _saved


@_register("auto-analyze")
def _run_auto_analyze(args: argparse.Namespace) -> None:
    import sys as _sys

    from ..extraction.intelligent_scraper import main as is_main
    _saved = _sys.argv[:]
    try:
        _sys.argv = ["auto-analyze"]
        _sys.argv.append(args.input)
        if hasattr(args, "output") and args.output:
            _sys.argv.extend(["-o", str(args.output)])
        if hasattr(args, "url") and args.url:
            _sys.argv.extend(["--url", str(args.url)])
        if getattr(args, "always_browser", False):
            _sys.argv.append("--always-browser")
        if getattr(args, "item_path", ""):
            _sys.argv.extend(["--item-path", str(args.item_path)])
        settings = None
        if getattr(args, "request", ""):
            from ..commands.task import compile_request

            # ★ 2026-11-27 修：比较对象必须是**被分析的网址**，不是 `args.input`。
            #
            #   `auto-analyze` 支持「本地 HTML 文件 + `--url` 指定原始网址」
            #   （离线夹具、抓下来再分析的常见用法）。旧实现拿需求里的网址去比
            #   `args.input`（那是文件路径），于是**只要用文件输入就一定报**
            #   「需求中的入口网址与分析网址不一致」—— 而用户什么都没做错，
            #   提示里的修复建议（去 `source.seeds` 补网址）也无从下手。
            settings = compile_request(
                args.request, fallback_url=str(getattr(args, "url", "") or args.input)
            )["task"]
            analysis_url = str(getattr(args, "url", "") or args.input)
            if settings["url"] != analysis_url:
                raise ValueError(
                    "需求中的入口网址与分析网址不一致："
                    f"需求写的是 {settings['url']}，本次分析的是 {analysis_url}"
                )
        if settings is None:
            is_main()
        else:
            is_main(task_settings=settings)
    finally:
        _sys.argv = _saved


@_register("c4a-fetch")
def _run_c4a_fetch(args: argparse.Namespace) -> None:
    import sys as _sys

    from ..sources.crawl4ai_bridge import main as c4a_main
    _saved = _sys.argv[:]
    try:
        _sys.argv = ["c4a-fetch", args.url]
        if args.stealth:
            _sys.argv.append("--stealth")
        if args.extract:
            _sys.argv.extend(["--extract", str(args.extract)])
        if args.output:
            _sys.argv.extend(["--output", str(args.output)])
        c4a_main()
    finally:
        _sys.argv = _saved


@_register("gen-templates")
def _run_gen_templates(args: argparse.Namespace) -> None:
    import sys as _sys

    from ..templates.apify_templates import main as gt_main
    _saved = _sys.argv[:]
    try:
        _sys.argv = ["gen-templates"]
        if hasattr(args, "list") and args.list:
            _sys.argv.append("--list")
        if hasattr(args, "generate") and args.generate:
            _sys.argv.extend(["--generate", str(args.generate)])
        if hasattr(args, "all") and args.all:
            _sys.argv.extend(["--all", str(args.all)])
        gt_main()
    finally:
        _sys.argv = _saved


@_register("browser-kernels")
def _run_browser_kernels(args: argparse.Namespace) -> None:
    """列出浏览器内核（只读，不启动浏览器、不联网）。

    这是 §15.16.7「主界面」的数据源。GUI 与 CLI 共用它，
    避免界面自己再推导一遍「哪个内核可用」而与槽位判断漂移。

    本地导入的内核也会出现在同一张表里 —— **隐藏状态比不做还糟**。
    """
    import json
    from pathlib import Path

    from ..services.browser_kernels import describe_kernels, list_kernels

    # `--local` 支持 `<路径>` 与 `<标签>=<路径>`
    local_entries: list[dict[str, str]] = []
    for raw in getattr(args, "local", None) or []:
        text = str(raw)
        if "=" in text:
            label, _, path_text = text.partition("=")
        else:
            label, path_text = "", text
        local_entries.append({"label": str(label), "path": str(path_text)})

    catalog_data = None
    catalog_path = str(getattr(args, "catalog", "") or "").strip()
    if catalog_path:
        try:
            catalog_data = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"无法读取 catalog：{exc}") from exc

    # 本地内核**探测版本**：驱动主版本必须与浏览器主版本一致，
    # 这条约束不能靠代码抹平，只能如实提前告知（§15.16.6）。
    from ..services.browser_kernel_probe import probe_kernel

    probes = [probe_kernel(entry["path"]) for entry in local_entries]

    options = list_kernels(catalog=catalog_data, local_kernels=local_entries)
    if getattr(args, "json_output", False):
        _json(
            {
                "kernels": [option.as_dict() for option in options],
                "local_probes": [probe.as_dict() for probe in probes],
            }
        )
        return
    print(describe_kernels(options))
    for probe in probes:
        if not probe.version:
            continue
        print(
            f"\n本地内核探测：{probe.path.name}"
            f"  版本 {probe.version}（{probe.detected_by}）"
        )
        hint = probe.driver_hint()
        if hint:
            print(f"  ⚠ {hint}")
        for warning in probe.warnings:
            print(f"  ⚠ {warning}")


@_register("components")
def _run_components(args: argparse.Namespace) -> None:
    from ..core.safe_action import require_explicit_apply

    # recipe 两个动作走独立入口：它们不碰 ComponentManager 的 zip 整包流程。
    if args.action in {"inspect-recipe", "install-recipe"}:
        _run_component_recipe(args)
        return

    # Wheel-Pack 组件执行：隔离子进程。
    if args.action == "run":
        _run_component_in_subprocess(args)
        return

    if args.action == "revoke":
        require_explicit_apply("components revoke")
        from ..core.runtime_paths import portable_data_root
        from ..services.component_market_receipts import revoke_catalog_installation

        if not args.receipt_id or not args.sha256 or not args.reason.strip():
            raise ValueError("components revoke 需要 --receipt-id、--sha256（当前收据摘要）和 --reason")
        root = Path(args.component_root) if args.component_root else portable_data_root() / "components"
        _json(revoke_catalog_installation(root, args.receipt_id, args.sha256,
                                           reason=args.reason, actor=args.actor))
        return
    if args.action in {"uninstall", "rollback"}:
        require_explicit_apply(f"components {args.action}")
    result = cmd_components.execute(
        args.action, package=args.package or "", name=args.name or "",
        allow_unsigned=bool(args.allow_unsigned), sha256=args.sha256 or "",
    )
    # `list` 额外报**总占用**：维护者要求「不设上限，但要让用户看到总共占多少」。
    # 统计的是已装目录的真实字节数，不是下载量估算。
    if args.action == "list" and isinstance(result, dict):
        from ..core.runtime_paths import portable_data_root
        from ..services.component_install import components_size_summary

        root = portable_data_root() / "components"
        try:
            result["size_summary"] = components_size_summary(root)
        except OSError:
            pass
    _json(result)


def _run_component_in_subprocess(args: argparse.Namespace) -> None:
    """在隔离子进程里运行 Wheel-Pack 组件。

    **为什么要子进程**：`paddle` / `cv2` / `scipy` 与宿主已加载的
    `PySide6` / `lxml` 同进程时极易触发原生库符号冲突；Linux 下部分库
    还要求进程启动前设环境变量。只在该子进程内挂载，宿主零污染。

    **启动前重新校验**：组件目录可能在上次校验之后被改动，子进程一旦
    起来就没有拦截机会，所以每次运行前按 `component.json` 重算哈希。

    摘要经 `--payload` 传入（JSON 字符串或 `@文件`），组件从 stdin 读、
    向 stdout 写一个 JSON 对象——与既有 `ocr-file-v1` 同形的 JSON-over-stdio。
    """
    import json
    from pathlib import Path

    from ..services.component_runner import (
        ComponentRunnerError,
        build_native_spec,
        build_wheelpack_spec,
        describe_spec,
        run_component_with_report,
        run_native_component_with_report,
    )

    component_dir = str(getattr(args, "component_dir", "") or "").strip()
    if not component_dir:
        raise SystemExit("components run 需要 --component-dir <已装配组件目录>") from command_exit(reason="config_invalid")
    root = Path(component_dir).expanduser()
    if not root.is_dir():
        raise SystemExit(f"组件目录不存在：{root}") from command_exit(reason="config_invalid")

    raw_payload = str(getattr(args, "payload", "") or "").strip()
    if raw_payload.startswith("@"):
        payload_file = Path(raw_payload[1:]).expanduser()
        if not payload_file.is_file():
            raise SystemExit(f"payload 文件不存在：{payload_file}") from command_exit(reason="config_invalid")
        raw_payload = payload_file.read_text(encoding="utf-8")
    try:
        payload = json.loads(raw_payload) if raw_payload else {}
    except json.JSONDecodeError as exc:
        raise SystemExit(f"--payload 不是合法 JSON：{exc}") from command_exit(reason="config_invalid")
    if not isinstance(payload, dict):
        raise SystemExit("--payload 顶层必须是 JSON 对象") from command_exit(reason="config_invalid")

    privacy = None
    delivery_config = getattr(args, "delivery_config", "")
    if delivery_config:
        from ..quality.delivery_privacy import delivery_privacy

        privacy = delivery_privacy(load_config(delivery_config), sharing=True)
    try:
        # **按组件形态分流**：`native`（浏览器内核）直接 exec 自带可执行文件，
        # 没有 site-packages；`wheel-pack` 走宿主 worker 挂载 site-packages。
        # 早先这里只有 wheel-pack 一条路，native 组件在运行阶段报
        # 「组件缺少 site-packages 目录」（真实 CI 踩到）。
        entry_file = root / "entry.json"
        entry_data = (
            json.loads(entry_file.read_text(encoding="utf-8"))
            if entry_file.is_file()
            else {}
        )
        runner_kind = str(entry_data.get("runner") or "")
        if not (getattr(args, "json", False) or getattr(args, "json_output", False)):
            print("正在校验并启动组件…", flush=True)
        if runner_kind == "native":
            native_spec = build_native_spec(root, entry_data)
            report = run_native_component_with_report(native_spec, payload)
            if not getattr(args, "json_output", False):
                print(f"组件：{native_spec.name} {native_spec.version}".rstrip())
                print(f"引擎：{native_spec.engine}（native）")
                print(f"入口：{native_spec.executable}")
        else:
            spec = build_wheelpack_spec(root)
            report = run_component_with_report(spec, payload)
            if not getattr(args, "json_output", False):
                print(describe_spec(spec))
        if not getattr(args, "json_output", False):
            print(f"已校验文件：{report.verified_files} 个")
        result = report.result
    except ComponentRunnerError as exc:
        raise SystemExit(str(exc)) from command_exit(reason=reason_from_exception_chain(exc, "component_invalid"))

    _json(privacy.sanitize(result) if privacy is not None else result)


def _run_component_recipe(args: argparse.Namespace) -> None:
    """recipe 装配的两个动作。

    **`install-recipe` 默认不下载**：从上游拉字节是显式的对外动作，
    与 `uninstall`/`rollback` 同一条纪律——必须 `--download` 才联网。
    不带标志时只做声明校验并打印将拉取的构件清单，让用户先看清再决定。
    """
    from ..services.component_install import (
        RecipeInstallError,
        describe_recipe,
        dumps_summary,
        install_recipe_file,
    )

    recipe = str(getattr(args, "recipe", "") or "").strip()
    if not recipe:
        raise SystemExit("components 需要 --recipe <recipe.json>") from command_exit(reason="config_invalid")

    if args.action == "inspect-recipe":
        try:
            _json(describe_recipe(recipe))
        except RecipeInstallError as exc:
            raise SystemExit(str(exc)) from command_exit(
                reason=reason_from_exception_chain(exc, "component_invalid"),
            )
        return

    component_root = str(getattr(args, "component_root", "") or "").strip()
    if not component_root:
        from ..core.runtime_paths import portable_data_root

        component_root = str(portable_data_root() / "components")

    if not getattr(args, "download", False):
        # 不给 --download：只校验 + 展示将拉什么，一个字节都不写。
        # 展示**两个数**：下载量与解压后磁盘占用。只给前者会形成虚假安全感
        # （`ocr-paddle` Linux 下载 322 MB，解压后约 600–700 MB）。
        try:
            plan = describe_recipe(recipe)
        except RecipeInstallError as exc:
            raise SystemExit(str(exc)) from command_exit(
                reason=reason_from_exception_chain(exc, "component_invalid"),
            )
        from ..services.component_install import format_bytes

        total = plan.get("declared_total_bytes")
        installed = plan.get("estimated_installed_bytes")
        # **两个数都要给**：只报下载量会形成虚假安全感 ——
        # `.whl` 是 ZIP，原生扩展解压后约为下载量的 2 倍。
        print(
            f"将安装组件 {plan['name']} {plan['version']}，"
            f"需拉取 {len(plan['artifacts'])} 个构件。"
        )
        if total is None or installed is None:
            print("  下载量：未知（有构件未声明大小）")
            print("  磁盘占用：未知（无法估算总量）")
        else:
            def amount(value: int) -> str:
                mib = 1024 * 1024
                if 0 < value < mib:
                    return "不足 1 MiB"
                if "declared_raw_bytes" in plan and value % mib:
                    whole, rest = divmod(value, mib)
                    return f"{whole}.{rest * 100 // mib:02d} MiB"
                return format_bytes(value)

            print(f"  下载量：{amount(total)}（{total} 字节）")
            if installed < 1024 * 1024:
                print("  磁盘占用：估算值不足 1 MiB（实际占用未知）")
            else:
                print(f"  磁盘占用：约 {amount(installed)}（解压后，估算）")
        if "declared_raw_bytes" in plan:
            print(f"  本平台已声明的 raw 输入：{plan['declared_raw_bytes']} 字节（按声明逐项累计，估算下限，非实测占用）")
        for item in plan["artifacts"]:
            # 内置构件没有 url（字节随包），显示来源而不是空行。
            if str(item.get("source") or "remote").lower() == "builtin":
                print(f"  - 内置（随包）：{item.get('builtin_path') or '（未声明路径）'}")
            else:
                print(f"  - {item['url']}")
        print("\n未加 --download，未做任何下载。确认无误后加 --download 执行。")
        return

    from ..core.config import DEFAULTS, AppConfig, deep_merge
    from ..security.egress import EgressBroker

    # 复用市场面板同一套出口策略：只限制私网目标、**强制开启审计**。
    # 第三方构件下载必须留痕——这一条不交给用户配置决定。
    raw = deep_merge(dict(DEFAULTS), {"egress": {"audit": True}})
    base = Path(Path(component_root).anchor or ".")
    raw.setdefault("project", {"name": "component-recipe", "workspace": str(base)})
    config = AppConfig(base, base, raw, base)

    try:
        summary = install_recipe_file(
            recipe, component_root, egress=EgressBroker(config)
        )
    except RecipeInstallError as exc:
        raise SystemExit(str(exc)) from command_exit(
                reason=reason_from_exception_chain(exc, "component_invalid"),
            )
    print(dumps_summary(summary))


@_register("models")
def _run_models(args: argparse.Namespace) -> None:
    """模型上游下载：``probe`` 只读；``download`` 联网拉权重。

    退出码（便于脚本/agent 面判断，不靠解析文案）：
    0 就绪/成功 · 3 本机无 PaddleOCR 运行时（预期降级）· 4 下载失败。
    """
    from pathlib import Path

    from ..services import model_download

    if args.action == "probe":
        report = model_download.probe()
        _json(report)
        return

    cache_dir = Path(args.cache_dir) if args.cache_dir else None
    report = model_download.download(args.source or None, cache_dir=cache_dir)
    _json(report)
    status = str(report.get("status", ""))
    if status == "cancelled":
        return
    if status == "unavailable":
        raise SystemExit(3) from command_exit(reason="dependency_missing")
    if status == "failed":
        raise SystemExit(4) from command_exit(reason="download_failed")


@_register("self-update")
def _run_self_update(args: argparse.Namespace) -> None:
    """应用自更新：``check`` 只读；``apply`` 覆盖应用文件 ⇒ 破坏性，先过显式确认。

    退出码四态（便于脚本/agent 面判断，不靠解析文案）：
    0 已最新 · 1 有可用更新 · 2 未配置信任根或更新源（fail-closed 禁用）· 3 失败。
    """
    from ..commands import self_update as cmd_self_update
    from ..core.safe_action import require_explicit_apply

    if args.self_update_command == "apply" and not args.dry_run:
        # 与 components uninstall 同一判据：argv 里没有 --yes/--apply 就一个字节都不写。
        require_explicit_apply("self-update apply")

    if args.self_update_command == "cleanup":
        payload, code = cmd_self_update.cleanup(app_root=None, yes=bool(args.confirm))
    elif args.self_update_command == "ignore":
        payload, code = cmd_self_update.ignore(
            config_path=args.config, clear=bool(getattr(args, "clear", False))
        )
    elif args.self_update_command == "apply":
        payload, code = cmd_self_update.apply(
            config_path=args.config, platform=args.platform or "", edition=args.edition or "",
            package=args.package or "", dry_run=bool(args.dry_run),
            full=bool(getattr(args, "full", False)),
            to_versions=bool(getattr(args, "to_versions", False)),
        )
    else:
        payload, code = cmd_self_update.check(
            config_path=args.config, platform=args.platform or "", edition=args.edition or "",
        )

    if getattr(args, "json_output", False):
        _json(payload)
    else:
        print(f"[{payload.get('status')}] {payload.get('detail')}")
        notes = str(payload.get("notes") or "").strip()
        if notes:
            print(notes)
    raise SystemExit(code)


# ── Commands requiring config ───────────────────────────────────
# 与旧分发路径一致：先 load_config 校验配置，再执行命令，
# 保证配置错误的报错内容与退出码不变。


@_register("preflight")
def _run_preflight(args: argparse.Namespace) -> None:
    from ..pipeline_ops.preflight import run_preflight

    config = load_config(args.config)
    report = run_preflight(config)
    _json(report)
    raise SystemExit(0 if report["ok"] else 1)


@_register("sample")
def _run_sample(args: argparse.Namespace) -> None:
    from ..services.application_service import ApplicationService

    result = ApplicationService(args.config).sample(pages=args.pages)
    _json(result)
    if not result["ok"]:
        raise SystemExit(1) from command_exit(reason="config_invalid")


@_register("control")
def _run_control(args: argparse.Namespace) -> None:
    from ..services.application_service import ApplicationService

    load_config(args.config)
    service = ApplicationService(args.config)
    actions = {
        "status": lambda: service.query()["run"],
        "pause": service.pause,
        "resume": service.resume,
        "stop": service.stop,
    }
    _json(actions[args.action]())


@_register("security-report")
def _run_security_report(args: argparse.Namespace) -> None:
    load_config(args.config)
    _json(cmd_security.execute(args.config))


@_register("worker")
def _run_worker(args: argparse.Namespace) -> None:
    load_config(args.config)
    _json(cmd_worker.execute(args.config, args.action, session=args.session or ""))


@_register("queue")
def _run_queue(args: argparse.Namespace) -> None:
    # 嵌套子命令：config 仅 submit 携带，其余参数按需 getattr 兜底
    _json(cmd_queue.execute(
        getattr(args, "action", ""),
        config=getattr(args, "config", ""),
        redis_url=getattr(args, "redis_url", None),
        local_path=getattr(args, "local_path", None),
        worker_id=getattr(args, "worker_id", ""),
        interval=getattr(args, "interval", 1.0),
        max_tasks=getattr(args, "max_tasks", None),
        executor=getattr(args, "executor", "backend"),
    ))


@_register("scene")
def _run_scene(args: argparse.Namespace) -> None:
    from ..commands import scene as cmd_scene

    _json(cmd_scene.execute(
        getattr(args, "scene_command", ""),
        config=getattr(args, "config", ""),
        scene=getattr(args, "scene", ""),
        path=getattr(args, "path", ""),
        candidate_id=getattr(args, "candidate_id", 0),
        limit=getattr(args, "limit", 100),
        pending_only=bool(getattr(args, "pending", False)),
        accepted_only=bool(getattr(args, "accepted", False)),
        min_fitness=getattr(args, "min_fitness", 0.2),
        min_trials=getattr(args, "min_trials", 3),
        apply=bool(getattr(args, "apply", False)),
    ))


@_register("timeline")
def _run_timeline(args: argparse.Namespace) -> None:
    _json(cmd_capsule.timeline(
        args.config, run_id=args.run, capsule_dir=args.capsule_dir, limit=args.limit,
    ))


@_register("replay")
def _run_replay(args: argparse.Namespace) -> None:
    _json(cmd_capsule.replay(
        args.config, run_id=args.run, field=args.field,
        stage=args.stage, capsule_dir=args.capsule_dir, timeout=args.timeout,
        record_index=args.record_index, response_id=args.response_id, capsule_id=args.capsule_id,
    ))


@_register("task")
def _run_desire(args: argparse.Namespace) -> None:
    """走查 R3.3：把中文需求解析接到 CLI（解析器此前只有 GUI 可达）。"""
    _json(cmd_task.compile_request(args.request, fallback_url=args.fallback_url))


@_register("transform")
def _run_transform(args: argparse.Namespace) -> None:
    result = cmd_transform.execute(
        args.source,
        args.target,
        maps=args.map,
        transform_steps=args.transform_steps,
        sorts=args.sort,
        group_by=args.group_by,
        aggregations=args.agg,
        src_format=args.src_format,
        dst_format=args.dst_format,
        dry_run=args.dry_run,
        confirm=args.confirm,
        batch_size=args.batch_size,
        max_records=args.max_records,
        on_error=args.on_error,
        preview_limit=args.preview_limit,
    )
    _json(result)
    # 走查 R2.2 / R5.1：**"没起作用"必须落到用户的终端上**，不能只躺在 JSON 里。
    # 两条都会静默产生"看起来成功了"的结果：变换没生效、以及文本列被拿去排序/求和。
    for key in ("notice_ineffective", "notice_numeric_text"):
        notice = result.get(key)
        if notice:
            print(f"\n⚠ {notice}", file=sys.stderr)
    summary = result.get("post_processing_summary")
    if summary:
        print(f"\nℹ {summary}", file=sys.stderr)


@_register("workspace")
def _run_workspace(args: argparse.Namespace) -> None:
    from ..core.safe_action import require_explicit_apply

    if args.action == "rollback":
        require_explicit_apply("workspace rollback")
    if args.action not in {"preview", "import"}:
        if not args.config:
            raise ValueError("当前工作区操作必须提供--config")
        load_config(args.config)
    _json(cmd_workspace.execute(args.config or "", args.action, target=args.target or "", kind=args.kind,
                                destination=getattr(args, "destination", "") or "",
                                expected_sha256=getattr(args, "expected_sha256", None)))


@_register("plan")
def _run_plan(args: argparse.Namespace) -> None:
    impact = getattr(args, "impact_run", None)
    share = getattr(args, "share_preview", None)
    revision_run = getattr(args, "revision_run", None)
    coverage = getattr(args, "coverage_preview", None)
    if coverage is not None:
        from ..core.errors import ConfigParseError
        from ..services.coverage_preview import preview_coverage

        if (getattr(args, "_ambiguous_fixture", False) or not coverage.strip() or not args.config.strip()
                or any(value is not None for value in (args.compare, args.output, impact, share, revision_run))):
            raise ConfigParseError("覆盖预估只接受一份配置和一份清单，不支持比较、其他预览或文件输出")
        _json(preview_coverage(args.config, coverage))
        return
    if impact is not None:
        if not args.compare or args.output or revision_run is not None or share:
            raise ValueError("重算预估需要 --compare；不能与暂停修订、共享预估或文件输出合用")
        from ..services.run_revision_preview import preview_finished_impact

        _json(preview_finished_impact(load_config(args.config), load_config(args.compare), impact))
        return
    if share:
        if args.compare or args.output or getattr(args, "revision_run", None):
            raise ValueError("共享预估只输出到 stdout，不能与计划比较或运行修订合用")
        from ..services.shared_seed_preview import preview_shared_seeds

        _json(preview_shared_seeds([Path(args.config), *(Path(path) for path in share)]))
        return
    if revision_run is not None:
        if not args.compare or args.output:
            raise ValueError("运行改目标预览需要 --compare，且只能输出到 stdout")
        from ..services.run_revision_preview import preview_run_revision

        _json(preview_run_revision(load_config(args.config), load_config(args.compare), revision_run))
        return
    load_config(args.config)
    _json(cmd_plan.execute(args.config, compare=args.compare or "", output=args.output or ""))


@_register("recovery")
def _run_recovery(args: argparse.Namespace) -> None:
    from ..core.safe_action import require_explicit_apply

    if args.action == "settle-ordered-stop":
        if (not args.run_id or getattr(args, "_recovery_repeated_run_id", False)
                or getattr(args, "_recovery_repeated_config", False) or args.apply or any(getattr(args, name, None) is not None for name in (
                    "backup", "limit", "offset", "fingerprint", "independent_lists", "check_all", "fewer_listed",
                ))):
            raise ValueError("settle-ordered-stop accepts only --config and one --run-id")
        _json(cmd_recovery.execute(args.config, args.action, run_id=args.run_id))
        return
    if args.action == "rollback-config":
        require_explicit_apply("recovery rollback-config")
    load_config(args.config)
    fingerprints = getattr(args, "fingerprint", None)
    selection = getattr(args, "independent_lists", None)
    check = getattr(args, "check_all", None)
    comparison = getattr(args, "fewer_listed", None)
    if comparison is not None and (
        selection is not None or check is not None or args.action != "coverage" or not args.run_id
        or len(comparison) != 1 or sorted(comparison[0]) != [1, 2]
    ):
        raise ValueError("fewer-listed 仅用于带 --run-id 的 coverage；请单独指定一次名册和观察的序号 1 2 或 2 1")
    if check is not None and (
        selection is not None or args.action != "coverage" or not args.run_id
        or len(check) != 1 or sorted(check[0]) != [1, 2]
    ):
        raise ValueError("check-all 仅用于显式 --run-id 的 coverage；请单独指定一次命题和检查记录的序号 1 2 或 2 1")
    if selection is not None and (
        args.action != "coverage" or not args.run_id or len(selection) != 1 or sorted(selection[0]) != [1, 2]
    ):
        raise ValueError("independent-lists 仅用于显式 --run-id 的 coverage，请指定一次主、旁清单序号 1 2 或 2 1")
    if fingerprints and args.action not in {"retry-failed", "retry-discovery"}:
        raise ValueError("fingerprint 仅用于 retry-failed / retry-discovery")
    if args.run_id and args.action not in {"coverage", "retry-discovery", "continue"}:
        raise ValueError("run-id 仅用于 coverage / retry-discovery / continue")
    if args.offset and args.action not in {"coverage", "failures"}:
        raise ValueError("offset 仅用于 coverage / failures 分页")
    _json(cmd_recovery.execute(args.config, args.action, limit=args.limit, backup=args.backup or "",
                              fingerprints=fingerprints, run_id=args.run_id, offset=args.offset or 0,
                              independent_lists=tuple(selection[0]) if selection else None,
                              check_all=tuple(check[0]) if check else None,
                              fewer_listed=tuple(comparison[0]) if comparison else None))


@_register("compare-runs")
def _run_compare_runs(args: argparse.Namespace) -> None:
    if getattr(args, "agenda_preview", False):
        if (getattr(args, "_ambiguous_fixture", False) or args.output is not None or args.field_times
                or args.field_ttl or args.freshness_at is not None or args.event_history is not None):
            raise ValueError("议程预览仅接受一个原始配置，不与事件回放、文件输出或时钟选项混用")
        from ..services.agenda_preview import preview_agenda
        from ..templates.formal_capture import load_public_config

        _json(preview_agenda(load_public_config(Path(args.config)), args.before_run, args.after_run))
        return

    field = getattr(args, "event_history", None)
    if field is not None:
        if (getattr(args, "_ambiguous_fixture", False) or args.output is not None or args.field_times
                or args.field_ttl or args.freshness_at is not None):
            raise ValueError("事件阶段回放只接受一个配置和阶段字段，不与写文件、字段时钟或时效选项混用")
        from ..services.event_history import replay_event_history
        from ..templates.formal_capture import load_public_config

        _json(replay_event_history(load_public_config(Path(args.config)), args.before_run, args.after_run, field))
        return

    from ..services.document_facade import compare_runs
    from ..state import StateStore  # 惰性：见模块 docstring

    rules = list(getattr(args, "field_ttl", None) or [])
    as_of_arg = getattr(args, "freshness_at", None)
    config = load_config(args.config)
    freshness = None
    rule_sources: dict[str, str] = {}
    if rules or as_of_arg is not None:
        from ..services.field_freshness import field_freshness, freshness_policy

        declared_fields = config.section("extract").get("fields") or {}
        declared = {name: spec["freshness_seconds"] for name, spec in declared_fields.items()
                    if isinstance(spec, dict) and type(spec.get("freshness_seconds")) is int} \
            if isinstance(declared_fields, dict) else {}
        explicit_names = {rule.rpartition("=")[0] for rule in rules}
        merged = [f"{name}={seconds}" for name, seconds in declared.items() if name not in explicit_names] + rules
        freshness = freshness_policy(merged, as_of_arg)
        rule_sources = {name: ("explicit" if name in explicit_names else "declared") for name in freshness[1]}
    with StateStore(config.workspace / "state.sqlite3") as state:
        report = compare_runs(state, args.before_run, args.after_run,
                              field_times=getattr(args, "field_times", False) or freshness is not None)
    if freshness is not None:
        report["field_freshness"] = field_freshness(report["field_times"], as_of=freshness[0], rules=freshness[1])
        report["field_freshness"]["rule_sources"] = rule_sources
    if args.output:
        target = Path(args.output).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        report["output"] = str(target)
    _json(report)


@_register("regression")
def _run_regression(args: argparse.Namespace) -> None:
    from ..services.regression_library import verify_regression_fixtures

    config = load_config(args.config)
    report = verify_regression_fixtures(config)
    _json(report)
    raise SystemExit(0 if report["ok"] else 1)


@_register("current-dataset")
def _run_current_dataset(args: argparse.Namespace) -> None:
    from ..services.current_dataset import materialize_current_dataset

    config = load_config(args.config)
    target = Path(args.output).expanduser() if args.output else None
    _json(materialize_current_dataset(config, target))


@_register("research-package")
def _run_research_package(args: argparse.Namespace) -> None:
    from ..services.research_package import create_research_package

    config = load_config(args.config)
    target = Path(args.output).expanduser().resolve()
    _json(create_research_package(config, target, include_raw=args.include_raw))


@_register("backup")
def _run_backup(args: argparse.Namespace) -> None:
    if args.backup_command == "restore":
        from ..services.research_package import restore_package

        _json(restore_package(Path(args.package), Path(args.target)))
        return
    from ..services.research_package import create_backup

    config = load_config(args.config)
    target = Path(args.output).expanduser().resolve()
    _json(create_backup(config, target, include_raw=args.include_raw))


@_register("cleanup")
def _run_cleanup(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    candidates = plan_retention(config)
    if args.apply:
        _json(apply_retention(config, candidates))
    else:
        _json({"dry_run": True, "candidates": serialize_plan(candidates)})


@_register("validate")
def _run_validate(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    errors, warnings = validate_config(config)
    # ★ 2026-12-03：迁移笔记得一起报。此前它只存在 `config.migration_notes`，
    #   而全仓没有一处读 —— 「config_version 比本体新」对用户是完全隐形的。
    _json({
        "ok": not errors,
        "errors": errors,
        "warnings": [*warnings, *config.migration_notes],
        "workspace": str(config.workspace),
    })
    raise SystemExit(1 if errors else 0) from command_exit(reason="config_invalid")


@_register("doctor")
def _run_doctor(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    report = run_doctor(config)
    _json(report)
    raise SystemExit(0 if report["ok"] else 1)


@_register("run")
@_register("resume")
def _run_run_or_resume(args: argparse.Namespace) -> None:
    load_config(args.config)
    result = cmd_run.execute(
        args.config, args.command,
        max_pages=args.max_pages,
        retry_failed=bool(getattr(args, "retry_failed", False)),
        retry_batch_from=getattr(args, "retry_batch_from", None),
        require_sample_match=bool(getattr(args, "require_sample_match", False)),
        progress=bool(getattr(args, "progress", False)),
        strict=bool(getattr(args, "strict", False)),
    )
    if not getattr(args, "json", False):
        cmd_run.print_submission_budget_cutoff(result)
    _json(result)
    raise SystemExit(int(result.get("exit_code", 0))) from command_exit(
        reason=str(result.get("failure_reason") or "internal_error"),
    )


@_register("status")
def _run_status(args: argparse.Namespace) -> None:
    output_format = "json" if getattr(args, "json", False) else args.format
    working_run = getattr(args, "working_run", None)
    cursor_input = getattr(args, "working_cursor", None)
    limit = getattr(args, "working_limit", None)
    if working_run is not None:
        from dataclasses import asdict

        from ..services.result_working_changes import WorkingCursor, read_working_changes

        if output_format != "json":
            raise ValueError("工作视图使用 JSON 输出")
        cursor = None
        if cursor_input is not None:
            stream, separator, seq = cursor_input.partition(":")
            if not separator or not stream or not seq.isascii() or not seq.isdecimal() or len(seq) > 19:
                raise ValueError("工作视图游标必须为 STREAM:SEQ")
            cursor = WorkingCursor(working_run, stream, int(seq))
        config = load_config(args.config)
        page = read_working_changes(config.workspace / "state.sqlite3", working_run,
                                    cursor=cursor, limit=100 if limit is None else limit)
        _json({"kind": "working_record_changes", "delivery": False, **asdict(page)})
        return
    if cursor_input is not None or limit is not None:
        raise ValueError("工作视图游标和条数要求同时指定 --working-run")
    explain_run = getattr(args, "explain_run", None)
    explain_ai = bool(getattr(args, "explain_ai", False))
    if explain_ai and explain_run is None:
        raise ValueError("模型解释需要同时指定 --explain-run")
    if explain_run is not None and output_format != "json":
        raise ValueError("失败解释使用 JSON 输出")
    result = cmd_status.execute(args.config, output_format=output_format)
    if explain_run is not None:
        from ..quality.diagnostic_assistant import explain_failure
        from ..security.egress import EgressBroker
        from ..services.ai_providers import build_provider

        loaded = load_config(args.config)
        provider = (build_provider(loaded.section("ai"), app_config=loaded, egress=EgressBroker(loaded))
                    if explain_ai else None)
        result["failure_explanation"] = explain_failure(loaded, run_id=explain_run, provider=provider)
    if output_format == "json":
        _json(result)


@_register("export")
def _run_export(args: argparse.Namespace) -> None:
    from ..services.application_service import ApplicationService

    load_config(args.config)
    service = ApplicationService(args.config)
    target = getattr(args, "retry_exporter", None)
    _json(service.export(args.run_id) if target is None else service.export(args.run_id, retry_exporter=target))


@_register("delivery")
def _run_delivery(args: argparse.Namespace) -> None:
    if args.delivery_action == "read-verified":
        from dataclasses import asdict

        from ..services.verified_delivery import VerifiedDeliveryUnavailableError, read_verified_delivery

        try:
            preview = read_verified_delivery(args.workspace, args.run_id, fmt=args.format, limit=args.limit)
        except (OSError, RuntimeError):
            # Path expansion/resolution can fail before the service opens its read-only receipt.
            # Keep that failure path-free even through the machine-readable CLI envelope.
            raise VerifiedDeliveryUnavailableError("无法核验指定运行的本机交付：工作区路径不可用") from None
        _json(asdict(preview))
        return

    from ..quality.delivery_privacy import delivery_privacy
    from ..services.delivery_bundle import create_bundle, preview_bundle, verify_bundle
    from ..services.delivery_views import load_unique_json, load_view, save_view

    if args.delivery_action == "fact-recall":
        from ..services.fact_recall import recall_fact_usage

        _json(recall_fact_usage(Path(args.config), args.field, [Path(item) for item in args.project],
                               output=Path(args.output) if args.output else None))
        return
    if args.delivery_action in {"fact-grant", "fact-use", "fact-refresh", "fact-revoke"}:
        from ..services import catalog_facts

        if getattr(args, "_ambiguous_fixture", False):
            raise ValueError("目录任务、授权编号和确认摘要均只能指定一次")
        if args.delivery_action == "fact-grant":
            _json(catalog_facts.grant(Path(args.config), Path(args.target), args.field, confirm=args.confirm_public))
        elif args.delivery_action == "fact-refresh":
            from ..services.catalog_refresh import refresh

            _json(refresh(Path(args.config), Path(args.target), args.grant, Path(args.quote),
                          args.price_ttl, confirm=args.confirm_public, public_https=args.public_https))
        elif args.delivery_action == "fact-use":
            supplement = (Path(args.supplement[0]), args.supplement[1]) if args.supplement else None
            _json(catalog_facts.use(Path(args.config), Path(args.target), args.grant, supplement=supplement))
        else:
            _json(catalog_facts.revoke(Path(args.config), args.grant))
        return
    if args.delivery_action == "tender-review":
        from ..services.tender_review import review_tenders

        if getattr(args, "_ambiguous_fixture", False):
            raise ValueError("公告路径与摘要参数各限指定一次")
        _json(review_tenders(
            Path(args.recipe), confirm=args.confirm, with_baseline=args.with_baseline,
            output=Path(args.output) if args.output else None,
            previous_input=Path(args.previous_input) if args.previous_input else None,
            previous_sha256=args.previous_sha256,
        ))
        return
    if args.delivery_action == "revision-table":
        from ..services.revision_table import review_revision_table

        if getattr(args, "_ambiguous_fixture", False):
            raise ValueError("修订表格路径和摘要参数限指定一次")
        _json(review_revision_table(
            Path(args.recipe), confirm=args.confirm, with_baseline=args.with_baseline,
            output=Path(args.output) if args.output else None,
        ))
        return

    if args.delivery_action == "revision-export":
        from ..services.revision_export import export_revision_snapshot

        if getattr(args, "_ambiguous_fixture", False):
            raise ValueError("修订导出各路径与摘要参数限指定一次")
        _json(export_revision_snapshot(
            Path(args.fixture), Path(args.materials), args.input_sha256, Path(args.output),
            previous_input=Path(args.previous_input) if args.previous_input else None,
            previous_sha256=args.previous_sha256,
        ))
        return
    if args.delivery_action == "revision-preview":
        if getattr(args, "review_links", False):
            from ..services.revision_links import review_revision_links

            unambiguous = args.materials and not getattr(args, "_ambiguous_fixture", False)
            _json(review_revision_links(Path(args.fixture), Path(args.materials) if unambiguous else None))
            return
        from ..services.document_facade import preview_revisions

        with Path(args.fixture).open("rb") as stream:
            raw = stream.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError("修订预览输入超过 2 MiB")
        import hashlib

        bundle = load_unique_json(raw)
        report = preview_revisions(bundle)
        if args.materials:
            from ..services.revision_materials import verify_revision_materials

            manifest = Path(args.materials)
            with manifest.open("rb") as stream:
                materials = stream.read(128 * 1024 + 1)
            if len(materials) > 128 * 1024:
                raise ValueError("修订材料清单超过 128 KiB")
            verified = verify_revision_materials(bundle, load_unique_json(materials), manifest.parent.resolve())
            report["material_verification"] = verified
            report["source_bytes_verified"] = not verified["issues"]
            if verified["issues"] and report["status"] == "ready_for_review":
                report["status"] = "materials_unverified"
        _json({**report, "input_sha256": hashlib.sha256(raw).hexdigest()})
        return
    if args.delivery_action == "transfer-crossref":
        from ..services.transfer_crossref import transfer_crossref

        if getattr(args, "_ambiguous_fixture", False):
            raise ValueError("教学材料和摘要只能指定一次")
        _json(transfer_crossref(args.examples, args.examples_sha256, args.parents, args.updates))
        return
    if args.delivery_action == "transfer-pairs":
        from ..services.transfer_pairs import transfer_pairs

        if getattr(args, "_ambiguous_fixture", False):
            raise ValueError("每项材料和摘要只能指定一次")
        if args.nested:
            from ..services.transfer_nested import transfer_nested

            _json(transfer_nested(args.examples, args.examples_sha256, args.calibration, args.calibration_sha256,
                                  args.holdout, args.holdout_sha256))
        else:
            _json(transfer_pairs(args.examples, args.examples_sha256, args.calibration, args.calibration_sha256,
                                 args.holdout, args.holdout_sha256, auto_pair=args.auto_pair))
        return
    if args.delivery_action == "transfer-reference":
        from ..services.reference_transfer import transfer_reference

        if getattr(args, "_ambiguous_fixture", False):
            raise ValueError("每项材料、摘要和标识只能指定一次")
        _json(transfer_reference(args.examples, args.examples_sha256, args.index, args.index_sha256,
                                 args.original, args.lot))
        return
    if args.delivery_action == "tender-lookup":
        from ..services.tender_lookup import lookup_tenders

        if getattr(args, "_ambiguous_fixture", False):
            raise ValueError("原始公告、标段及索引摘要各限指定一次")
        _json(lookup_tenders(args.index, original=args.original, lot=args.lot, index_sha256=args.index_sha256))
        return
    if args.delivery_action == "verify":
        _json(verify_bundle(Path(args.bundle)))
        return
    if args.delivery_action == "view-save":
        with Path(args.definition).open("rb") as stream:
            definition = stream.read(128 * 1024 + 1)
        if len(definition) > 128 * 1024:
            raise ValueError("命名交付视图定义超过 128 KiB")
        _json(save_view(Path(args.view_dir), load_unique_json(definition)).to_dict())
        return
    config = load_config(args.config)
    if args.delivery_action == "column-accept":
        from ..services.column_revisions import accept_column

        _json(accept_column(config, run_id=args.run_id, record_id=args.record_id, field=args.field,
                            json_path=args.json_path, confirm=args.confirm, reason=args.reason))
        return
    if args.delivery_action == "column-show":
        from ..services.column_revisions import show_column

        _json(show_column(config, run_id=args.run_id, record_id=args.record_id, revision=args.revision))
        return
    if args.delivery_action == "column-share":
        from ..services.column_revisions import share_column

        _json(share_column(config, Path(args.output), run_id=args.run_id, record_id=args.record_id,
                           revision=args.revision, fields=args.field))
        return
    if args.delivery_action == "page-markdown" and args.retry_auto:
        from ..services.page_markdown_stage import retry_auto_delivery
        if args.record_id:
            raise ValueError("--retry-auto 重试的是整次运行的交付，不能同时选择 --record-id")
        receipt = retry_auto_delivery(config, args.run_id, Path(args.output))
        _json(receipt)
        if receipt["status"] != "succeeded" or receipt.get("receipt_saved") is False:
            reason = "config_invalid" if receipt.get("error_type") in {"FileExistsError", "PageMarkdownError"} else "internal_error"
            raise SystemExit(1) from command_exit(reason=reason)
        return
    privacy = delivery_privacy(config, sharing=True)
    if args.delivery_action == "page-markdown":
        from ..extraction.page_markdown import PageMarkdownError
        from ..services.page_markdown_delivery import export_page_markdown

        try:
            receipt = export_page_markdown(config, Path(args.output), args.run_id, record_id=args.record_id, privacy=privacy)
        except PageMarkdownError as exc:
            # Keep the existing manual command's JSON error type and retry semantics.
            raise ValueError(str(exc)) from exc
        _json(receipt)
        return
    if args.delivery_action == "branch-refresh":
        from ..services.delivery_branches import refresh_delivery_branch

        _json(refresh_delivery_branch(config, args.run_id, privacy=privacy))
        return
    database = config.workspace / "state.sqlite3"
    view_dir = Path(args.view_dir) if args.view_dir else config.workspace / "delivery_views"
    view = load_view(view_dir, args.view) if args.view else None
    if args.delivery_action == "branch-preview":
        from ..services.delivery_branches import preview_delivery_branches

        assert view is not None
        _json(preview_delivery_branches(database, args.run_id, view, Path(args.conditions), privacy=privacy, config=config))
        return
    if args.delivery_action == "branch-materialize":
        from ..services.delivery_branches import materialize_delivery_branches

        assert view is not None
        _json(materialize_delivery_branches(database, args.run_id, view, Path(args.conditions),
                                          Path(args.destination), privacy=privacy, config=config))
        return
    if args.delivery_action == "route-preview":
        from ..services.delivery_route_compare import preview_routes

        candidate = load_config(args.against_config)
        assert view is not None
        _json(preview_routes((config, args.run_id, privacy),
                             (candidate, args.against_run_id, delivery_privacy(candidate, sharing=True)),
                             view, Path(args.definition)))
        return
    if args.delivery_action == "trend-preview":
        from ..services.delivery_trend import preview_delivery_trend

        assert view is not None
        _json(preview_delivery_trend(database, args.run_id, view, Path(args.definition), privacy=privacy))
        return
    if args.delivery_action == "view-preview":
        assert view is not None
        _json(preview_bundle(database, args.run_id, view, limit=args.limit, offset=args.offset, privacy=privacy))
        return
    _json(create_bundle(database, Path(args.output), args.run_id, args.field, view=view, privacy=privacy))


@_register("preview-notifications")
def _run_notification_preview(args: argparse.Namespace) -> None:
    from ..state.record_notification_policy import preview_notification_policy

    with Path(args.fixture).open("rb") as file:
        raw = file.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("通知预演输入超过 8 MiB")
    fixture = json.loads(raw)
    if not isinstance(fixture, dict) or set(fixture) != {"history", "previous_policy", "proposed_policy"}:
        raise ValueError("需要 history、previous_policy 与 proposed_policy")
    if not isinstance(fixture["history"], list) or not all(
        isinstance(fixture[field], dict) for field in ("previous_policy", "proposed_policy")
    ):
        raise ValueError("history 应为数组，两份规则应为对象")
    _json(preview_notification_policy(fixture["history"], fixture["previous_policy"], fixture["proposed_policy"]))


@_register("result-facets")
def _run_result_facets(args: argparse.Namespace) -> None:
    from ..services.result_facets import load_quality_snapshot

    config = load_config(args.config)
    snapshot = load_quality_snapshot(config.workspace / "state.sqlite3", args.run_id)
    record_ids = None
    if snapshot.reason is None:
        record_ids = [
            record.record_id for record in snapshot.select(args.status, query=args.query, offset=args.offset,
                                                           limit=args.limit)
        ]
    _json({"run_id": snapshot.run_id, "counts": None if snapshot.counts is None else dict(snapshot.counts),
           "reason": snapshot.reason, "record_ids": record_ids})


@_register("search")
def _run_search(args: argparse.Namespace) -> None:
    # B4-1：记录全文检索。检索语义全在 `StateStore.search_records` 一处，
    # 这里只把 argparse 参数透传过去 —— 不在 handler 里另写一份查询或排序。
    load_config(args.config)
    _json(cmd_search.execute(
        args.config,
        args.text,
        run_id=getattr(args, "run_id", None),
        limit=int(getattr(args, "limit", 50)),
        offset=int(getattr(args, "offset", 0)),
    ))


@_register("reprocess")
def _run_reprocess(args: argparse.Namespace) -> None:
    missing_column = getattr(args, "missing_column", None)
    if getattr(args, "plan_only", False) and not missing_column:
        raise ValueError("plan-only 仅与 --missing-column 合用")
    if missing_column:
        if not args.run_id or not args.json_path:
            raise ValueError("补列须同时指定 --run-id 与 --json-path")
        if args.selection or args.record_id or args.preview_field:
            raise ValueError("补列不能与单格预览或选区混用")
        from ..services.column_backfill import column_backfill, column_backfill_plan

        column_config = load_config(args.config)
        policy = load_config(args.column_policy_config) if getattr(args, "column_policy_config", None) else None
        if args.plan_only:
            _json(column_backfill_plan(column_config, run_id=args.run_id, field=missing_column,
                                       json_path=args.json_path, policy_config=policy))
        else:
            _json(column_backfill(column_config, run_id=args.run_id, field=missing_column,
                                  json_path=args.json_path, policy_config=policy))
        return
    selection = getattr(args, "selection", None)
    if selection is not None:
        if not args.run_id or any(value is not None for value in (args.record_id, args.preview_field, args.json_path)):
            raise ValueError("选区试算必须指定 --run-id，不能混用单记录参数")
        from ..services.column_preview import preview_selected_missing

        _json(preview_selected_missing(load_config(args.config), run_id=args.run_id, selection=Path(selection)))
        return
    if args.preview_field is not None or args.json_path is not None:
        if not all(value and value.strip() for value in (args.run_id, args.record_id, args.preview_field, args.json_path)):
            raise ValueError("单列只读预演必须同时指定 --run-id、--record-id、--preview-field 和 --json-path")
        from ..services.column_preview import preview_column

        _json(preview_column(load_config(args.config), run_id=args.run_id, record_id=args.record_id,
                             field=args.preview_field, json_path=args.json_path))
        return

    from ..pipeline import Pipeline  # 惰性：见模块 docstring

    config = load_config(args.config)
    with Pipeline(config) as pipeline:
        summary = pipeline.reprocess_records(args.run_id, record_id=args.record_id)
    _json(summary)
    if summary["status"] == "failed":
        # 重提取汇总记录失败数，但不区分具体原因；不要从摘要文案猜能否重试。
        raise SystemExit(1) from command_exit(reason="internal_error")


@_register("serve")
def _run_serve(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    serve(config, args.host, args.port)


@_register("benchmark")
def _run_benchmark_cmd(args: argparse.Namespace) -> None:
    from ._main import _run_benchmark

    load_config(args.config)
    _run_benchmark(args)


@_register("convert")
def _run_convert(args: argparse.Namespace) -> None:
    """P3-2 任意格式互转：Reader × Writer = N×N 矩阵。"""
    # 第 2 批：经由 facade，组件化时只改一处。
    from ..services.document_facade import convert_with_preset, convertx_module

    # 保留模块引用而不是 `OutputRule = ...` 这种大写局部变量：
    # 后者会触发 N806（局部变量名混用类名风格），读者也会误以为它是导入的类。
    _convertx = convertx_module()
    convertx_convert = convert_with_preset
    quiet = bool(getattr(args, "quiet", False))

    def check_plugin_reply(reply: object, operation: str) -> None:
        """Convert/preset return native objects on success, but a mapping on failure."""
        if not isinstance(reply, Mapping):
            return
        from ..security.redaction import redact_log_text

        match reply:
            case {"ok": False, "error": {"code": str(code), "message": str(message)}} if code.strip() and message.strip():
                code, message = redact_log_text(code), redact_log_text(message)
            case _:
                code, message = "invalid_plugin_reply", "document-workbench 返回了无法识别的转换响应。"

        # plugin_failure covers input and dependency errors too; don't infer a
        # retry policy or an exit code from the plugin's free-text message.
        incompatible = code in {"invalid_plugin_reply", "unsupported_operation"}
        if not quiet:
            print(f"convert: {operation} [{code}]: {message}", file=sys.stderr)
        _json({
            "ok": False, "command": "convert", "operation": operation, "exit_code": 1,
            "error": {"code": code, "message": message},
        })
        raise SystemExit(1) from command_exit(
            reason="plugin_invalid" if incompatible else "internal_error",
            suggestion=("请确认宿主与 document-workbench 插件的版本兼容。"
                        if incompatible else "请查看插件返回的 error.message，按具体原因处理。"),
        )

    preset = None
    if getattr(args, "preset_file", None) or getattr(args, "preset", None):
        if not getattr(args, "preset", None):
            print("convert: --preset-file 需要同时指定 --preset NAME", file=sys.stderr)
            raise SystemExit(2) from command_exit(reason="config_invalid")
        from ..services.document_facade import convertx_preset

        try:
            preset = convertx_preset(args.preset, args.preset_file)
        except (KeyError, ValueError) as exc:
            print(f"convert: {exc}", file=sys.stderr)
            raise SystemExit(2) from command_exit(reason="config_invalid", suggestion=str(exc))
        check_plugin_reply(preset, "convertx.preset")
        for warning in preset.warnings:
            print(f"convert: WARN {warning}", file=sys.stderr)

    preset_kwargs = dict(preset.convert_kwargs) if preset else {}
    table = str(getattr(args, "table", "records"))
    compression = str(getattr(args, "compression", "zstd"))
    on_error = str(getattr(args, "on_error", "skip"))
    if table == "records":
        table = str(preset_kwargs.get("table", table))
    if compression == "zstd":
        compression = str(preset_kwargs.get("compression", compression))
    if on_error == "skip":
        on_error = str(preset_kwargs.get("on_error", on_error))
    nested = bool(getattr(args, "nested", False) or preset_kwargs.get("nested", False))
    flat = bool(getattr(args, "flat", True) and not nested)

    rule_kwargs: dict[str, Any] = dict(preset.output_rule) if preset else {}
    if getattr(args, "output_dir", None):
        rule_kwargs["directory"] = args.output_dir
    if getattr(args, "on_conflict", None):
        rule_kwargs["on_conflict"] = args.on_conflict
    if getattr(args, "name_template", None):
        rule_kwargs["template"] = args.name_template
    if getattr(args, "preserve_timestamps", False):
        rule_kwargs["preserve_timestamps"] = True
    output_rule = _convertx.OutputRule(**rule_kwargs) if rule_kwargs else None

    options: dict[str, Any] = dict(preset.options) if preset else {}
    options.update({
        "reader_jsonl": {"flat": flat},
        "writer_jsonl": {"nested": nested},
        "reader_duckdb": {"table": table},
        "writer_duckdb": {"table": table},
        "writer_parquet": {"compression": compression},
    })
    result = convertx_convert(
        args.src,
        args.dst,
        src_format=getattr(args, "src_format", None) or None,
        dst_format=getattr(args, "dst_format", None) or None,
        options=options,
        table=table,
        compression=compression,
        on_error=on_error,
        output_rule=output_rule,
    )
    check_plugin_reply(result, "convertx.convert")
    if not quiet:
        written = result.extra.get("written_records")
        if result.status == "skipped":
            status = "⏭ 已跳过"
        elif result.status == "completed_with_errors":
            status = "⚠ 转换完成（有跳过记录）"
        elif result.warnings:
            status = "⚠ 转换完成（有异常）"
        else:
            status = "✅ 转换完成"
        # ★ 人类可读摘要一律走 stderr：stdout 必须保持**纯 JSON**，
        #   否则 `omnicrawler convert ... | jq` 这类管道会被这段文本打断（P2-2 唯一真 bug）。
        print(
            f"{status}: {result.source_format} → {result.target_format} "
            f"写入 {written if written is not None else '未知'} 行, {len(result.columns)} 列 -> {result.output_path}",
            file=sys.stderr,
        )
        for w in result.warnings:
            print(f"  ⚠ {w}", file=sys.stderr)
    _json({
        "ok": result.status != "skipped",
        "status": str(result.status),
        "source_format": result.source_format,
        "target_format": result.target_format,
        "rows": result.rows,
        "written_records": result.extra.get("written_records"),
        "columns": result.columns,
        "warnings": result.warnings,
        "issues": [
            {"code": issue.code, "message": issue.message, "severity": issue.severity}
            for issue in result.issues
        ],
        "output": str(result.output_path) if result.output_path else None,
        "extra": result.extra,
    })



@_register("notifications")
def _run_notifications(args: argparse.Namespace) -> None:
    from ..services.record_notifications import dispatch, report
    config = load_config(args.config)
    if args.action == "retry":
        from ..core.safe_action import require_explicit_apply
        require_explicit_apply("notifications retry")
        _json(dispatch(config, force=True, event_ids=set(args.event_id)))
    else:
        _json(report(config))
