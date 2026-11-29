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
    "plugins.revocation_check": (
        "「启动时检查已装插件是否被吊销」。吊销裁决本身有效（安装/更新时 fail-closed，"
        "含墓碑），缺的是**启动期对已装插件的回扫** —— 已装插件在目录被吊销后"
        "不会在下次启动时被拦下。接线要引入启动期 IO 与缓存失败模式，需单独决策。"
    ),
    "tuning.adaptive_window": (
        "自适应闭环的信号历史窗口。唯一的消费者是 runtime/auto_pilot.py 的 "
        "SignalHistory。★ AutoPilot **类**在生产代码里零调用（模块只被 "
        "omnicrawler/__init__.py 的兼容别名表登记为公开 API，docstring 里的 "
        "pilot = AutoPilot(config) 是唯一「用法」）。真正在跑的自适应是 "
        "live_concurrency.DomainAdmission，它用自己的 live_history_window。"
        "所以这个键**现在没有生效路径**；要先决定 AutoPilot 是否还要保留，"
        "再谈接不接。"
    ),
    "tuning.adaptive_cooldown_seconds": (
        "自适应降档后的冷却时间。DomainAdmission 里没有「冷却」概念 ——"
        "它每次 observe 都重新按延迟/错误率算，降档可以立刻回升。"
        "接线要先定义冷却语义（多久内不允许回升），属行为变更，需单独决策。"
    ),
    "plugins.subprocess_max_concurrent": (
        "全局并发会话上限。唯一的读取点是 plugin_keepalive.KeepaliveSessionPool ——"
        "而那个模块本身**还没有接线**（登记在 check_source_wiring 的 _FRAMEWORK_PRECEDENT）。"
        "所以这个键当前不生效：真正的并发控制走 resource_broker。"
        "两件要一起接：keepalive 池 + 这个上限。"
    ),
}

#: 这些键只在 GUI 序列化 / 模板 / 文档里出现，`src` 运行路径不读 —— 属已知形态。
#:
#: ★ 2026-11-29：**清零了**。此前这里有三个键
#: （``extract.review_low_confidence`` / ``updates.detect_same_url_changes`` /
#: ``updates.keep_versions``），当时认为它们「只在模板/序列化里出现，运行路径不读」
#: 是**已知形态**。实际上那不是「已知形态」，是**三个缺陷**：
#: 模板里写了 true/false，用户以为能控制行为，而运行路径根本没读它们。
#:
#: 三个都已接线（见 MEMORY.md 第 53 轮）。保留这个空集合是为了给下一个人
#: 一个明确的位置：**如果你要往这里加东西，先确认它不是又一个缺陷。**
_SERIALIZER_ONLY: set[str] = set()


def _flatten(defaults: dict, prefix: str = "") -> list[str]:
    keys: list[str] = []
    for name, value in defaults.items():
        key = f"{prefix}{name}"
        keys.append(key)
        if isinstance(value, dict):
            keys.extend(_flatten(value, key + "."))
    return keys


#: 只做**校验**、不做**消费**的模块。
#:
#: ★ 2026-11-29 补的一个洞：本门禁第一版把 **所有** 读取都算成消费，
#: 于是 validate_config 里那条 tuning.get("adaptive_cooldown_seconds") < 0
#: 让这个键看起来「已被消费」—— 实际上除了校验器没有第二个读者，
#: 改它的值不会有任何效果。**校验通过 ≠ 生效**。
#:
#: 排除这两个文件后再查，立刻暴露出三个真缺陷：
#: adaptive_cooldown_seconds / run_control_poll_min_seconds /
#: run_control_poll_max_seconds（都只被校验器读过）。
_VALIDATION_ONLY_MODULES = frozenset({"config.py", "config_defaults.py"})


def _read_keys(source_root: Path) -> set[str]:
    """收集 src 里所有「读配置键」的字符串常量。

    **不包含**只做校验的模块（见 _VALIDATION_ONLY_MODULES）——
    校验器读它只是为了判「类型/区间合法」，不代表运行时真的用它。
    """
    read: set[str] = set()
    for path in (source_root / "omnicrawler").rglob("*.py"):
        if path.name in _VALIDATION_ONLY_MODULES:
            continue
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
    # ★ 间接读取：配置键名可能被存成常量再间接使用。
    #   例：security/tls_scope.py 的 SCOPE_KEY = "tls_insecure_domains"
    #   而真正读配置的地方是 scope.get(SCOPE_KEY)。
    #   不认这一层会把它误报成「零读取点」。
    #
    #   判据：只要某个模块里有一个常量等于该键名，
    #   且那个常量名在别处被引用，就算「有消费者」。
    read |= _read_keys_via_constants(source_root)
    return read


def _read_keys_via_constants(source_root: Path) -> set[str]:
    """配置键名先存成常量、再被间接使用的情形。"""
    found: set[str] = set()
    sources = [
        p for p in (source_root / "omnicrawler").rglob("*.py")
        if p.name not in _VALIDATION_ONLY_MODULES
    ]
    texts = {}
    for path in sources:
        try:
            texts[path] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    for _path, text in texts.items():
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            if not (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
                continue
            for target in node.targets:
                if not isinstance(target, ast.Name):
                    continue
                name = target.id
                # 这个常量名必须在别处**真的被用过**。
                # ★ 不能只看其他模块：tls_scope.py 自己定义 SCOPE_KEY
                # 并在同一个文件里 scope.get(SCOPE_KEY) 使用它。
                # 判据：除了那行赋值，这个名字还出现过吗。
                occurrences = sum(
                    other_text.count(name) for other_text in texts.values()
                )
                if occurrences > 1:
                    found.add(str(node.value.value))
    return found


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
