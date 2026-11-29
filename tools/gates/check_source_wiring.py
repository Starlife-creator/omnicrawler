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
    prefix = re.compile(r'import_module\(\s*f["\'][\w.{}]*?(["\'])')
    for path, _is_package in modules.values():
        text = path.read_text(encoding="utf-8", errors="replace")
        targets.update(literal.findall(text))
        for match in prefix.finditer(text):
            # f-string 前缀形如 f"._parsers.{name}" —— 取 "{" 之前的部分
            raw = match.group(0)
            head = raw.split("{", 1)[0]
            head = re.sub(r'.*import_module\(\s*f["\']\.?', "", head)
            if head:
                targets.add("omnicrawler." + head.rstrip("."))
    return targets


def _expand_prefix_targets(targets: set[str], modules: dict[str, tuple[Path, bool]]) -> set[str]:
    """前缀目标覆盖其下所有模块（``omnicrawler.cli._parsers`` ⇒ 每个子模块）。

    包也用同一规则：``import omnicrawler.gui.core.config_model`` 必然先导入
    包 ``omnicrawler.gui.core``，所以包的 ``__init__.py`` 不能算零调用。
    """
    expanded = set(targets)
    for name in modules:
        for target in targets:
            if name == target or name.startswith(target + ".") or target.startswith(name + "."):
                expanded.add(name)
                break
    return expanded


def _spec_hiddenimports() -> set[str]:
    targets: set[str] = set()
    for spec in (_ROOT / "packaging").glob("*.spec"):
        text = spec.read_text(encoding="utf-8", errors="replace")
        targets.update(re.findall(r'["\'](omnicrawler(?:\.[\w]+)+)["\']', text))
    return targets


def find_unwired(source_root: Path) -> list[tuple[str, Path]]:
    """返回 [(模块全名, 文件路径)]，按名字排序。"""
    modules = _collect_modules(source_root)
    imported = _imported_names(modules)
    aliases = _alias_targets(source_root)
    specs = _spec_hiddenimports()
    dynamic = _dynamic_import_targets(modules)

    covered = _expand_prefix_targets(imported | aliases | specs | dynamic, modules)

    unwired: list[tuple[str, Path]] = []
    for name, (path, _is_package) in sorted(modules.items()):
        if name in _FRAMEWORK_PRECEDENT or name in _STRUCTURAL_EXEMPT:
            continue
        if name in covered:
            continue
        unwired.append((name, path))
    return unwired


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
    args = parser.parse_args(argv)

    source_root = Path(args.source_root)
    modules = _collect_modules(source_root)
    if not modules:
        print(f"{BAD_MARK} 未在 {source_root}/omnicrawler 找到任何模块 —— 扫描失效，判红")
        return 1

    unwired = find_unwired(source_root)

    if args.json:
        print(json.dumps({
            "ok": not unwired,
            "modules": len(modules),
            "unwired": [{"module": name, "path": str(path)} for name, path in unwired],
            "framework_precedent": sorted(_FRAMEWORK_PRECEDENT),
        }, ensure_ascii=False, indent=2))
    else:
        print(f"扫描模块数：{len(modules)}")
        print(f"框架先例登记：{len(_FRAMEWORK_PRECEDENT)}")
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
