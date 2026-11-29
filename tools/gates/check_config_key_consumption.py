"""配置键消费门禁：DEFAULTS 里声明的每个键必须有**读取点**，或登记为未消费并写明原因。

## 这个门禁解决什么

2026-11-29 实测：``audit.chain_enabled``（默认 True）、``audit.strict_chain``、
``audit.chain_path`` 三个键都在 ``config_defaults`` 里、都在 ``validate_config``
里做类型校验，但**代码从未实例化 ``AuditChain``** —— 配置项存在、校验通过、
运行时毫无效果。这比「缺这个功能」更糟：它让用户以为某个安全承诺已经生效。

同类的还有（本轮实测扫出）：

| 键 | 问题 |
| --- | --- |
| ``plugins.subprocess_memory_mb`` | 注释写「Job Object / rlimit 内存上限」，而 sandbox 模块自述「AppContainer 资源限额注入仍待实现」 |
| ``plugins.session_restart_on_error`` | 语义是「崩溃后是否重 spawn」，而适配器**刻意**不自动重启（确定性） |
| ``plugins.revocation_check`` | 声明「启动时拉 catalog 检查吊销」，无读取点 |
| ``plugins.trust_roots`` | 声明「额外信任根」，签名校验未消费 |

## 判据

对 ``DEFAULTS`` 里的每个叶子键，要求满足**任一**：

1. 在 ``src/`` 里被读取：``.get("<key>")`` / ``["<key>"]`` / ``section("<key>")``；
2. 登记在 ``_NOT_YET_CONSUMED`` 里，并写清「它现在到底是干什么的」。

第 2 类是**如实登记**而不是豁免：登记项的价值在于「让人知道这个键还不生效」，
而不是假装它有。若要拒绝这类键，应该从 ``DEFAULTS`` 删掉它。

## 为什么不按「父段是否被读」判断

``plugins`` 段整体当然被读（paths / permission_grants …），但段内单个键可以
从来没被消费 —— 那正是 ``subprocess_memory_mb`` 的形态。必须逐叶子键判。
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

OK_MARK = "[OK]"
BAD_MARK = "[FAIL]"

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

#: 已声明但**尚未被消费**的键：值是「它现在到底是干什么的」。
#: 每一条都必须能让读者判断「这算不算缺陷」。不写原因的登记等于没登记。
_NOT_YET_CONSUMED = {
    "plugins.trust_roots": (
        "企业自建市场的额外信任根。签名校验目前只读 plugins.trust_public_key "
        "（单根）；多根合成需要先定义「多根时的信任语义」，属规则变更，未做。"
    ),
    "plugins.revocation_check": (
        "启动时拉 catalog 检查已装插件是否被吊销。吊销判定在 catalog 层已实现，"
        "但**启动期**自动检查没有接线（当前只在显式刷新目录时判）。"
    ),
    "plugins.subprocess_memory_mb": (
        "注释写的是「Job Object / rlimit 内存上限」，但 plugin_os_sandbox 自述"
        "「AppContainer 资源限额注入仍待实现」—— **这个键目前不生效**。"
        "保留是因为它已在 examples 的企业配置里出现（用户照抄会以为有限制）。"
        "接线前应先明确：超限时是 kill 会话还是拒绝加载。"
    ),
    "plugins.session_restart_on_error": (
        "「会话崩溃后是否自动重 spawn」。当前适配器**刻意**不重启（保持确定性，"
        "错误不因重试而变得不可复现）。这个键存在会让人以为可以开启。"
    ),
    "tuning.adaptive_window": "自适应限流的统计窗口；限流实现改读 tuning 的其他键，此键未接线。",
    "tuning.adaptive_audit_limit": "同上（自适应审计条数上限），未接线。",
    "tuning.live_history_window": "现场监控历史窗口；GUI 用固定值，未接线。",
    "tuning.live_audit_limit": "现场监控审计条数上限，未接线。",
    "tuning.live_domain_capacity": "现场监控按域容量，未接线。",
    "browser.kernel_family": "浏览器内核族选择；按平台自动判定，此键未接线（模板里有引用）。",
    "ai.fallback": "AI 回退链；AI 模块只读 mode/default_provider，回退顺序写死在代码里。",
    "plugins.subprocess_max_concurrent": (
        "全局并发会话上限。唯一的读取点是 plugin_keepalive.KeepaliveSessionPool ——"
        "而那个模块本身**还没有接线**（登记在 check_source_wiring 的 _FRAMEWORK_PRECEDENT）。"
        "所以这个键当前不生效：真正的并发控制走 resource_broker。"
        "两件要一起接：keepalive 池 + 这个上限。"
    ),
}

#: 这些键只在 GUI 序列化 / 模板 / 文档里出现，`src` 运行路径不读 —— 属已知形态。
_SERIALIZER_ONLY = {
    "extract.review_low_confidence",
    "updates.detect_same_url_changes",
    "updates.keep_versions",
}


def _flatten(defaults: dict, prefix: str = "") -> list[str]:
    keys: list[str] = []
    for name, value in defaults.items():
        key = f"{prefix}{name}"
        keys.append(key)
        if isinstance(value, dict):
            keys.extend(_flatten(value, key + "."))
    return keys


def _read_keys(source_root: Path) -> set[str]:
    """收集 src 里所有「读配置键」的字符串常量。"""
    read: set[str] = set()
    for path in (source_root / "omnicrawler").rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name in {"get", "section", "pop", "setdefault"} and node.args:
                    first = node.args[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        read.add(first.value)
            elif isinstance(node, ast.Subscript):
                key = node.slice
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    read.add(key.value)
    return read


def find_unconsumed(source_root: Path) -> list[str]:
    from omnicrawler.core.config import DEFAULTS

    read = _read_keys(source_root)
    missing: list[str] = []
    for key in _flatten(DEFAULTS):
        leaf = key.rsplit(".", 1)[-1]
        if leaf in read:
            continue
        if key in _NOT_YET_CONSUMED or key in _SERIALIZER_ONLY:
            continue
        missing.append(key)
    return missing


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass

    parser = argparse.ArgumentParser(description="配置键消费门禁")
    parser.add_argument("--source-root", default=str(_ROOT / "src"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    source_root = Path(args.source_root)
    if not (source_root / "omnicrawler").is_dir():
        print(f"{BAD_MARK} 找不到 {source_root}/omnicrawler —— 扫描失效，判红")
        return 1

    from omnicrawler.core.config import DEFAULTS

    total = len(_flatten(DEFAULTS))
    missing = find_unconsumed(source_root)

    if args.json:
        print(json.dumps({
            "ok": not missing,
            "keys": total,
            "unconsumed": missing,
            "registered": sorted(_NOT_YET_CONSUMED),
        }, ensure_ascii=False, indent=2))
    else:
        print(f"DEFAULTS 键路径：{total}")
        print(f"已登记「尚未消费」：{len(_NOT_YET_CONSUMED)}")
        if missing:
            print(f"{BAD_MARK} 以下键既没有读取点，也没有登记原因：")
            for key in missing:
                print(f"  - {key}")
            print()
            print("修法三选一：")
            print("  1) 接上读取点（首选）；")
            print("  2) 从 DEFAULTS 删掉（确认不需要时）；")
            print("  3) 登记进 _NOT_YET_CONSUMED，并写清它现在到底是干什么的。")
        else:
            print(f"{OK_MARK} 所有配置键都有读取点或已登记理由")

    return 0 if not missing else 1


if __name__ == "__main__":
    sys.exit(main())
