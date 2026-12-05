"""反向索引：src/omnicrawler 下的模块必须至少有一个**真实调用者**。

## 这个门禁解决什么

tools/gates/check_tool_wiring.py 已经管住了「tools/ 下写了就忘」。
同一种缺陷在源码侧更贵，而且**更隐蔽**：

| 模块 | 声称的能力 | 生产调用方 |
| --- | --- | --- |
| plugins/plugin_defense.py | 沙箱四道纵深 | 0（2026-11-29 才接上）|
| plugins/security_metrics.py | 隔离率 / 沙箱失败率 | 0 |
| security/audit_chain.py | 防篡改审计哈希链 | 0 |
| gui/views/download_channels.py | 四类下载通道说明 | 0 |
| gui/widgets/form_feedback.py | 表单校验反馈 | 0 |

这些模块的**单元测试全是绿的**，因为测试问的是「这个函数算得对不对」，
不是「有没有人调用它」。而 docs 与 CHANGELOG 已经把能力当成已有承诺
写给用户了 —— 于是「文档承诺了一个不存在的功能」这件事没有任何门禁会红。

## 判据

对 src/omnicrawler 下的每个模块，要求满足**任一**：

1. 被另一个 src 模块静态 import；
2. 被 importlib.import_module("<全名>") 这类**字符串动态导入**命中；
3. 在 omnicrawler/__init__.py 的兼容别名表里（"name": "pkg.module"）；
4. 被 packaging/*.spec 的 hiddenimports 显式引用（便携包需要）；
5. 登记在 _FRAMEWORK_PRECEDENT 里并写清理由（见下）。

## 「框架先例」为什么允许存在

有些模块是**按方案预先落地、等上层接线**的（例如代理池的确定性状态机）。
这类不该一律判红 —— 但必须**显式登记**，理由是「让人知道它还没有调用者」
比「假装它有」诚实。登记项要写清「缺的是哪一步接线」。

## 空集合判红

如果一个模块都没扫到，说明扫描本身坏了（路径改了、AST 解析全失败）。
这种情况判红而不是「通过」—— 否则门禁会在失效时保持绿色。
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

OK_MARK = "[OK]"
BAD_MARK = "[FAIL]"

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

#: 已明确「按方案落地、等上层接线」的模块。
#: 值是「缺的是哪一步」，必须能指向一条具体的接线动作。
_FRAMEWORK_PRECEDENT: dict[str, str] = {
    "omnicrawler.fetching.proxy_pool": (
        "代理池的确定性状态机（选择/粘性/摘除/冷却）已闭环并有单测，"
        "缺的是把多代理接入 httpx transport 的实际切换与连通性探测 —— "
        "需要真实代理环境才能验收（本机没有），硬接会让配置里的单个 proxy 被绕过。"
        "接线点：async_fetcher._build_client 的 proxy 参数"
    ),
    "omnicrawler.plugins.plugin_keepalive": (
        "跨 run 长驻会话池已闭环并有单测，缺的是 run 生命周期钩子"
        "（acquire/release 要绑到 Pipeline.run 的终态）；"
        "在 hook 事件分发稳定前接线会让「同 run 内复用」与「跨 run 复用」语义混淆。"
        "接线点：plugin_subprocess_adapter._ensure"
    ),
    # ---- 2026-12-05：本门禁修好「恒绿」之后暴露的真红名单 ----
    #
    # ★★ 登记**不是豁免**：每一条都必须写清「缺的是哪一步接线」。本门禁的
    # docstring 写着「只绿不调用是最贵的一种幻觉」，而它自己因为
    # _expand_prefix_targets 的前缀条件在真实仓库上恒绿 —— 修复后这批才显形。
    #
    # ★ 逐条判据分三类：
    #   [文档已承诺] 必须在报告/CHANGELOG 里点名「文档说的能力实际不存在」；
    #   [纯内部模块] 只缺接线，删掉不影响任何对外承诺；
    #   [待决策]     需要维护者裁定删还是接。
    "omnicrawler.data": (
        "[纯内部模块] b2_domain_mappings_default.yaml 的容器包（只导出 yaml 数据）。"
        "缺的是「谁读这份默认映射表」的接线 —— 目前没有任何生产代码 import 它。"
        "接线点：mirror_presets / b2 域名映射的消费方（需先确认该表是否还有用）"
    ),
    "omnicrawler.fetching.archives": (
        "[文档已承诺] 安全压缩包解压（zip/tar 双路径，判据与 archive_security 同源）。"
        "它此前靠别名表 `omnicrawler.archives` 被当成「有调用者」；现在别名表不算了，"
        "真实调用方缺失。docs/SECURITY_AND_COMPLIANCE.md 与 CODING_STANDARDS.md 都提到它。"
        "接线点：services/updater.apply_archive 的调用链（需核实是否已改用 core.archive_security）"
    ),
    "omnicrawler.gui.core.state_query_service": (
        "[纯内部模块] src/tests/docs 三处零引用（实测）。docs/GUI_STATE_LOADING.md 提过它。"
        "接线点：无 —— 需维护者裁定删除或接线"
    ),
    "omnicrawler.pipeline_ops.pdf_region": (
        "[待决策] PDF 页面框选字段的编排层。services/document_facade.py 里有同名能力的"
        "另一条实现路径（PDF 能力已插件化到 document-workbench）。"
        "接线点：需确认它是否已被 plugin 侧取代 —— 若是被取代则应删除，避免两套 PDF 入口"
    ),
    "omnicrawler.pipeline_ops.pipeline_stages": (
        "[纯内部模块] 阶段接口定义（Protocol），有单测无生产调用者。"
        "接线点：Pipeline 按 plan/policy/fetch/... 顺序执行时是否应经这层抽象 —— "
        "若实现已直接写在 pipeline/ 下，则该抽象层是死代码"
    ),
    "omnicrawler.plugins.plugin_contract_suite": (
        "[纯内部模块] 契约 2 自测套件。唯一 src 引用是 plugin_sdk_contract2.py:54 的"
        "**示例字符串**（写在生成的脚手架文本里），不是真实 import。"
        "接线点：需要一个「宿主跑插件自测」的入口（如 plugins selftest 命令）"
    ),
    "omnicrawler.quality.diagnostic_experience": (
        "[文档已承诺] create_redacted_support_bundle（脱敏诊断包）。"
        "★ docs/PRIVACY.md:19 承诺「写入诊断包的 URL 会自动脱敏」、"
        "core/errors.py:189 的兜底建议写「请查看失败诊断包」—— 而**没有任何入口能生成它**。"
        "接线点：新增 support-bundle 命令 + GUI「导出诊断包」菜单项"
    ),
    "omnicrawler.quality.evidence_ledger": (
        "[文档已承诺] ★ docs/RESEARCH_AND_FUSION.md:156 写它「多路径交叉验证…✅ 已融合」，"
        "而 src 内除别名表外零引用。接线点：assess_record 的证据链需经它落账 —— "
        "或把文档那行改成如实描述"
    ),
    "omnicrawler.quality.pii_redaction": (
        "[文档已承诺] Luhn 银行卡 + 18 位身份证加权校验。唯一 src 提及是"
        "security/redaction.py:136 的**注释**（说「那里才有 Luhn 校验」）。"
        "而 quality_report.py 实际用的是更弱的三正则计数（无校验位）。"
        "接线点：build_quality_report 的 pii_candidates 换成 pii_report(...)"
    ),
    "omnicrawler.review.review_feedback": (
        "[文档已承诺] 人工复核反馈语料。docs/OPERATIONS.md:132-139 让用户打开"
        "review_queue.csv —— 该文件**全仓无人产出**（导出器不写它）。"
        "接线点：_export_delivery 产出 review_queue.csv + 一个消费它的复核回写入口"
    ),
    "omnicrawler.runtime.auto_pilot": (
        "[待决策] 自适应执行闭环。★ tuning.adaptive_window / adaptive_cooldown_seconds "
        "两个配置键已登记在 check_config_key_consumption 的 _NOT_YET_CONSUMED，"
        "理由正是「AutoPilot 类在生产代码里零调用」。"
        "接线点：先决定 AutoPilot 是否保留 —— 真正在跑的自适应是 live_concurrency.DomainAdmission"
    ),
    "omnicrawler.runtime.repository": (
        "[纯内部模块] Repository 端口定义（Protocol）。ARCHITECTURE.md 声明"
        "「持久化由 Repository 端口隔离」，而实现直接用 StateStore。"
        "接线点：需维护者裁定 —— 是把 StateStore 收敛到该端口，还是删掉这层未兑现的抽象"
    ),
    "omnicrawler.runtime.stdlib_bundle": (
        "[纯内部模块] src/tests/docs 三处零引用（实测）。有单测。"
        "接线点：无 —— 需维护者裁定删除或接线"
    ),
    "omnicrawler.security.data_governance": (
        "[文档已承诺] 敏感字段检测。quality/pii_redaction.py:6 的注释说它"
        "「只按字段值整体匹配」—— 两者是同一问题的两套实现，都未接线。"
        "接线点：与 pii_redaction 一并决定保留哪一套"
    ),
    "omnicrawler.services.benchmark_corpus": (
        "[纯内部模块] 基准语料。有单测无生产调用者；docs/BENCHMARKING.md 提过。"
        "接线点：services/benchmarking.py 是否应从它取语料"
    ),
    "omnicrawler.services.pdf_quality_benchmark": (
        "[文档已承诺] docs/BENCHMARKING.md 与 TASK_ACCEPTANCE_LEDGER.md 提到它。"
        "唯一 src 提及是 quality/amounts.py:10 的 import 注释。"
        "接线点：benchmark 命令的 pdf 档位"
    ),
    "omnicrawler.services.quality_benchmark": (
        "[文档已承诺] 同上（docs/BENCHMARKING.md）。有 4 个测试文件引用它但生产零调用。"
        "接线点：benchmark 命令的 quality 档位"
    ),
    "omnicrawler.services.field_spec": (
        "[纯内部模块] 字段规格定义。src 里的 field_spec 命中全是**同名局部变量**"
        "（easyspider_bridge.py:167 的 `field_spec: dict`、visual_selector 的 docstring），"
        "不是对这个模块的 import —— 命名撞车造成的假引用。"
        "接线点：无 —— 需维护者裁定删除或接线"
    ),
    "omnicrawler.services.product_metrics": (
        "[纯内部模块] 自动化有效性度量。src/docs 零引用（实测），只有单测与"
        "tests/integration/archive/ 下的归档测试。"
        "接线点：无 —— 需维护者裁定删除或接线"
    ),
    "omnicrawler.services.release_reliability": (
        "[纯内部模块] 发布可靠性（金丝雀）判定。src/docs 零引用（实测）。"
        "接线点：无 —— 需维护者裁定删除或接线"
    ),
}

#: 这些模块天然没有「被 import」的调用者，豁免并说明原因。
_STRUCTURAL_EXEMPT: dict[str, str] = {
    "omnicrawler.__main__": "__main__ 入口由 python -m 调用",
    "omnicrawler.cli.__main__": "__main__ 入口由 python -m 调用",
    "omnicrawler.gui.__main__": "__main__ 入口由 python -m 调用",
}


def _module_name(source_root: Path, path: Path) -> tuple[str, bool]:
    """返回 (模块全名, 是否包)。包的 ``__init__.py`` 的「自身模块名」就是包名。"""
    relative = path.relative_to(source_root).with_suffix("")
    parts = list(relative.parts)
    is_package = parts[-1] == "__init__"
    if is_package:
        parts = parts[:-1]
    return ".".join(parts), is_package


def _collect_modules(source_root: Path) -> dict[str, tuple[Path, bool]]:
    modules: dict[str, tuple[Path, bool]] = {}
    for path in sorted((source_root / "omnicrawler").rglob("*.py")):
        name, is_package = _module_name(source_root, path)
        if name:
            modules[name] = (path, is_package)
    return modules


def _imported_names(modules: dict[str, tuple[Path, bool]]) -> set[str]:
    """收集全部静态 import 的目标（含函数内惰性导入）。

    ★ 相对导入的基准：**包的 ``__init__.py`` 以包自身为基准**
    （``gui/delegates/__init__.py`` 里 ``from .central_area import X`` 解析成
    ``omnicrawler.gui.delegates.central_area``）。第一版把它按「普通模块」处理，
    基准多退了一层，于是 **60 多个 GUI 模块被误判成零调用** —— 门禁本身坏了。
    """
    imported: set[str] = set()
    for name, (path, is_package) in modules.items():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        base_pkg = name if is_package else (name.rsplit(".", 1)[0] if "." in name else "")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    parts = base_pkg.split(".") if base_pkg else []
                    keep = len(parts) - (node.level - 1)
                    resolved = parts[:keep] + (node.module.split(".") if node.module else [])
                    target = ".".join(resolved)
                else:
                    target = node.module or ""
                if target:
                    imported.add(target)
                    for alias in node.names:
                        imported.add(f"{target}.{alias.name}")
    return imported


def _alias_targets(source_root: Path) -> set[str]:
    """omnicrawler/__init__.py 兼容别名表的目标（形如 "plugins.plugin_sandbox"）。"""
    init = source_root / "omnicrawler" / "__init__.py"
    if not init.is_file():
        return set()
    text = init.read_text(encoding="utf-8", errors="replace")
    targets = set(re.findall(r'"([a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)+)"', text))
    return {"omnicrawler." + target for target in targets}


def _dynamic_import_targets(modules: dict[str, tuple[Path, bool]]) -> set[str]:
    """动态导入目标：字符串常量 + f-string 前缀（注册表式分发）。

    ``cli/_main.py`` 用 ``import_module(f"._parsers.{name}", __package__)`` 按域
    加载子解析器。那不是「写了没人用」，而是**登记表形态的正规分发** ——
    门禁必须认它，否则会把一整个正则 CLI 面误判成死代码。
    """
    targets: set[str] = set()
    literal = re.compile(r'import_module\(\s*["\']([\w.]+)["\']')
    #: f-string 模板（引号内的部分）单独捕获，避免 ``group(0)`` 截断。
    prefix = re.compile(r'import_module\(\s*f["\']([\w.{}]*?)(["\'])')
    for name, (path, is_package) in modules.items():
        text = path.read_text(encoding="utf-8", errors="replace")
        targets.update(literal.findall(text))
        # ★ 2026-12-05 修正：**相对导入要按所在包解析**。
        #
        # ``cli/_main.py`` 写的是 ``import_module(f"._parsers.{name}", __package__)``
        # —— 前导点是**相对当前包**的意思，真实目标是
        # ``omnicrawler.cli._parsers``，不是 ``omnicrawler._parsers``。
        # 原实现无条件拼 ``"omnicrawler." + head``，于是丢了 ``cli`` 这一层，
        # 9 个 ``_parsers`` 子模块全部被误判成零调用（实测）。
        #
        # 包的基准：``__init__.py`` 的模块名就是包名本身；普通模块取其父包。
        base_pkg = name if is_package else (name.rsplit(".", 1)[0] if "." in name else "")
        for match in prefix.finditer(text):
            template = match.group(1)
            head = template.split("{", 1)[0]
            if not head:
                continue
            if head.startswith("."):
                # 相对导入：剥掉前导点，按所在包补全。
                depth = len(head) - len(head.lstrip("."))
                parts = base_pkg.split(".") if base_pkg else []
                if depth > 1:
                    parts = parts[: len(parts) - (depth - 1)]
                tail = head.lstrip(".").rstrip(".")
                target = ".".join([*parts, tail]) if tail else ".".join(parts)
                if target:
                    targets.add(target)
            else:
                targets.add(head)

        # ★ 2026-12-05：**登记表式分发**。
        #
        # ``cli/_main.py`` 有一张 ``SECTION_ORDER`` 表，``build_parser()`` 按表里的
        # 名字动态加载 ``_parsers/<name>``。子模块名**只出现在表里**，源码中没有任何
        # 静态导入点 —— 只认 f-string 前缀会把 8 个子模块误判成零调用。
        #
        # 判据：同一模块里既有「``import_module(f".<pkg>.{var}", __package__)``」
        # 这种按变量分发的形态，**又**有一张字符串元组表 ⇒ 把表里的每个名字展开成
        # ``<pkg>.<name>``。表本身由 ``tests/unit/cli/test_cli_sections.py``
        # 单独守（「_parsers/ 下每个模块都必须在表里」），这里只负责让 wiring
        # 门禁不与它矛盾。
        #
        # ★ 只在**确实存在按变量动态导入**的模块里展开，避免把无关模块里的
        # 字符串元组（比如配置项清单）误当成模块名。
        for match in prefix.finditer(text):
            template = match.group(1)
            if not template.startswith(".") or "{" not in template:
                continue
            head = template.split("{", 1)[0]
            if not head:
                continue
            depth = len(head) - len(head.lstrip("."))
            parts = base_pkg.split(".") if base_pkg else []
            if depth > 1:
                parts = parts[: len(parts) - (depth - 1)]
            leaf_pkg = head.lstrip(".").rstrip(".")
            pkg = ".".join([*parts, leaf_pkg]) if leaf_pkg else ".".join(parts)
            if not pkg:
                continue
            for table in re.finditer(r"=\s*\(([^()]*)\)", text):
                for pair in re.findall(r"\"([a-z_][a-z0-9_]*)\"|'([a-z_][a-z0-9_]*)'", table.group(1)):
                    leaf = pair[0] or pair[1]
                    if leaf:
                        targets.add(f"{pkg}.{leaf}")
    return targets


def _expand_prefix_targets(targets: set[str], modules: dict[str, tuple[Path, bool]]) -> set[str]:
    """目标覆盖其自身；包被自己的子模块导入时也算有调用者。

    ★★ 2026-12-05 实测：**原实现让这条门禁在真实仓库上完全空转**。
    原条件有三个：

    1. ``name == target``                        —— 精确命中（对）
    2. ``name.startswith(target + ".")``         —— **导入包 ⇒ 覆盖其下全部子模块**（错）
    3. ``target.startswith(name + ".")``         —— 导入子模块 ⇒ 覆盖其父包（对）

    第 2 条是致命的：``targets`` 里几乎总含根包 ``omnicrawler``（任何
    ``from omnicrawler.x import y`` 都会登记 ``omnicrawler.x`` 与别名表里的
    ``omnicrawler.*``），于是 **522 个模块里 521 个**靠
    ``"omnicrawler".startswith(...)`` 这条前缀关系被判定为「有调用者」。
    实测：``find_unwired()`` 恒返回空，门禁**恒绿** —— 它的 docstring
    （:16-18）写着「只绿不调用是最贵的一种幻觉」，而它自己正是那个幻觉。

    ★ 语义纠正：导入一个包**不会**让它下面的每个子模块都被执行。
    ``import omnicrawler.gui.core.config_model`` 只保证
    ``omnicrawler.gui.core`` 的 ``__init__.py`` 被执行（Python 的包初始化
    语义）—— 条件 3 表达的正是这件事。反过来（条件 2）不成立：导入
    ``omnicrawler`` 不会加载 ``omnicrawler.quality.pii_redaction``。

    ★ 唯一保留的前缀语义是**登记表式分发**：``cli/_main.py`` 用
    ``import_module(f"._parsers.{name}", __package__)`` 按域加载子解析器，
    那是动态导入（已由 ``_dynamic_import_targets`` 单独处理），不靠条件 2。
    """
    expanded = set(targets)
    for name in modules:
        for target in targets:
            # 精确命中；或「导入的 target 是本模块的子模块」⇒ 本模块作为包
            # 必然已被执行（Python 包初始化语义）。
            if name == target or target.startswith(name + "."):
                expanded.add(name)
                break
    return expanded


def _spec_hiddenimports() -> set[str]:
    targets: set[str] = set()
    for spec in (_ROOT / "packaging").glob("*.spec"):
        text = spec.read_text(encoding="utf-8", errors="replace")
        targets.update(re.findall(r'["\'](omnicrawler(?:\.[\w]+)+)["\']', text))
    return targets


def _subprocess_module_targets(modules: dict[str, tuple[Path, bool]]) -> set[str]:
    """以「子进程模块入口」形态被调用的目标。

    ★ 2026-12-05 实测缺口：``runtime/worker_main`` 与 ``services/component_worker``
    是**真实的生产调用方** —— ``execution_backend.py:248`` 用
    ``[sys.executable, "-m", "omnicrawler.runtime.worker_main", …]`` 启动它们，
    ``component_runner.py:270`` 用 ``python -m omnicrawler.services.component_worker``。
    但本门禁原有的三个识别器都不认这种形态：

    - ``_imported_names``：那是 **import 语句**，``-m`` 不是 import；
    - ``_dynamic_import_targets``：只认 ``importlib.import_module(...)``；
    - ``_spec_hiddenimports``：只读 ``packaging/*.spec``。

    于是两个有真实调用者的模块被判成零调用 —— 判据漏了，不是模块没用。

    ★ 这里只认 ``-m`` / ``__main__`` 这类**明确的模块入口**形态；
    普通的模块全名字符串（比如配置值、错误信息）不算 —— 那会把
    「文档里提过」误当成「有人调用」，正是本门禁要防的幻觉。
    """
    targets: set[str] = set()
    # 形态 1：命令行里的 ``-m omnicrawler.a.b``
    dash_m = re.compile(r"\s-m\s+[\"']?(omnicrawler(?:\.[\w]+)+)")
    # 形态 2：字符串字面量里的完整模块名（配合 ``-m`` 变量拼接的场合）。
    #   只在**同一文件里确实出现 ``-m``** 时才采信，避免把文档性提及算成调用。
    literal = re.compile(r"[\"'](omnicrawler(?:\.[\w]+)+)[\"']")
    for path, _is_package in modules.values():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in dash_m.finditer(text):
            targets.add(match.group(1))
        if "-m" in text or "__main__" in text:
            for match in literal.finditer(text):
                targets.add(match.group(1))
    return targets


def find_unwired(
    source_root: Path,
    *,
    alias_counts_as_caller: bool = False,
) -> tuple[list[tuple[str, Path]], list[str]]:
    """返回 ``(零调用模块, 仅靠别名表通过的模块)``，前者按名字排序。

    ★ 2026-12-05：别名表**默认不算生产调用者**（``alias_counts_as_caller=False``）。

    为什么：``omnicrawler/__init__.py`` 的 ``_DEPRECATED_MODULE_MAP`` 是
    **向后兼容重定向**，不是生产调用。把它算作「有调用者」等于让
    「写了没接」的模块靠一行兼容映射就通过 —— 而本门禁 docstring 自己写着
    「只绿不调用是最贵的一种幻觉」。

    ``--legacy-alias-ok`` 保留旧行为，但报告里**单列** ``alias_only`` 清单：
    那些模块即使在旧判据下也只靠兼容映射活着，需要逐个判断
    「接线 / 删除 / 登记进 ``_FRAMEWORK_PRECEDENT``」。
    """
    modules = _collect_modules(source_root)
    imported = _imported_names(modules)
    aliases = _alias_targets(source_root)
    specs = _spec_hiddenimports()
    dynamic = _dynamic_import_targets(modules)
    subprocess_entries = _subprocess_module_targets(modules)

    real = _expand_prefix_targets(imported | specs | dynamic | subprocess_entries, modules)
    with_alias = _expand_prefix_targets(
        imported | aliases | specs | dynamic | subprocess_entries, modules
    )
    covered = with_alias if alias_counts_as_caller else real

    unwired: list[tuple[str, Path]] = []
    alias_only: list[str] = []
    for name, (path, _is_package) in sorted(modules.items()):
        if name in _FRAMEWORK_PRECEDENT or name in _STRUCTURAL_EXEMPT:
            continue
        if name in covered:
            # 只靠别名表活着的：即使放行也要让人看见。
            if name in with_alias and name not in real:
                alias_only.append(name)
            continue
        unwired.append((name, path))
    return unwired, sorted(alias_only)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass

    parser = argparse.ArgumentParser(description="src 模块零调用门禁")
    parser.add_argument("--source-root", default=str(_ROOT / "src"))
    parser.add_argument("--json", action="store_true", help="输出机器可读结果")
    parser.add_argument(
        "--legacy-alias-ok",
        action="store_true",
        help="兼容别名表也算「有调用者」（旧行为）。默认不算 —— 别名表是向后兼容重定向，不是生产调用。",
    )
    args = parser.parse_args(argv)

    source_root = Path(args.source_root)
    modules = _collect_modules(source_root)
    if not modules:
        print(f"{BAD_MARK} 未在 {source_root}/omnicrawler 找到任何模块 —— 扫描失效，判红")
        return 1

    unwired, alias_only = find_unwired(
        source_root, alias_counts_as_caller=args.legacy_alias_ok
    )

    if args.json:
        print(json.dumps({
            "ok": not unwired,
            "modules": len(modules),
            "unwired": [{"module": name, "path": str(path)} for name, path in unwired],
            "alias_only": alias_only,
            "alias_counts_as_caller": bool(args.legacy_alias_ok),
            "framework_precedent": sorted(_FRAMEWORK_PRECEDENT),
        }, ensure_ascii=False, indent=2))
    else:
        print(f"扫描模块数：{len(modules)}")
        print(f"框架先例登记：{len(_FRAMEWORK_PRECEDENT)}")
        print(f"别名表算调用者：{'是（--legacy-alias-ok）' if args.legacy_alias_ok else '否（默认）'}")
        if alias_only:
            print(f"仅靠兼容别名表通过的模块：{len(alias_only)}")
            for name in alias_only:
                print(f"  ~ {name}")
            print()
        if unwired:
            print(f"{BAD_MARK} 以下模块没有任何生产调用者，也没有登记理由：")
            for name, path in unwired:
                print(f"  - {name}")
                print(f"      {path.relative_to(_ROOT)}")
            print()
            print("修法三选一：")
            print("  1) 接到真实调用点（首选 —— 写好的代码不接线等于不存在）；")
            print("  2) 删除（确认不再需要时）；")
            print("  3) 登记进本文件的 _FRAMEWORK_PRECEDENT，并写清「缺的是哪一步接线」。")
        else:
            print(f"{OK_MARK} 所有 src 模块都有调用者或已登记理由")

    return 0 if not unwired else 1


if __name__ == "__main__":
    sys.exit(main())
