"""插件声明依赖 → **只读导入根**解析（单一职责纯函数；不做任何降级）。

## 为什么需要这个模块

契约 2 子进程以 `python -I -S` 启动（`plugin_backend.resolve_backend_command`），
`-S` 切断 site 注入 ⇒ 插件 `import httpx` 必然 `ModuleNotFoundError`。
宿主侧此前**没有任何通道**把已安装的第三方包交给子进程，于是「插件声明依赖」
这件事只停留在预检的一句 warning 上（`plugin_dependency_check`），
真正跑起来还是半途 `ImportError`。

本模块只回答一个问题：**声明的依赖各自落在哪个目录，那个目录能不能作为只读根交给子进程**。

## 三条硬边界（都不是约定，是本文件里的代码）

1. **只读**：这里产出的根只允许进「读」集合。写入根是
   `plugin_unix_enforcement._RUNTIME_ROOTS_ENV`，本模块**永不**产出它。
2. **不逃逸**：每个根都经 `Path.resolve()` 解析后用 `is_relative_to` 校验必须落在
   允许的 base（宿主 `sys.path` / `sys.prefix` / `sys.base_prefix` 的已解析目录）之内；
   包目录本身也单独校验一次 —— 否则 site-packages 里一个指向 `/etc` 的符号链接
   会让「授权读 site-packages」变成「授权读 /etc」。
3. **不静默降级**：找不到的依赖进 `missing`，形态非法或解析后逃逸的进 `rejected`；
   两者任一非空 ⇒ `ok` 为假 ⇒ 调用方**必须拒载**（不是 warning）。

## 判据只留一处

依赖名与范围复用 `plugin_dependency_versions.declared_dependencies` /
`import_name_candidates`，探测用 `importlib.util.find_spec`（不自己拼 site-packages 路径）。
`finder` / `bases` 可注入，只为让「逃逸」这类无法用真实安装构造的场景可被单测钉住。
"""
from __future__ import annotations

import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from .plugin_dependency_check import import_name_candidates
from .plugin_dependency_versions import declared_dependencies, distribution_version_issue

__all__ = ["DependencyRoots", "allowed_bases", "resolve_dependency_roots"]

#: 可探测的模块名形态：点分标识符。**刻意不含** `-` / `/` / `..` ——
#: 声明名先由 `import_name_candidates` 归一出候选，再由本正则筛掉非法候选，
#: 因此 `..`、`a/b`、带控制字符的名字永远不会进 `find_spec`。
_MODULE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")


@dataclass(frozen=True, slots=True)
class DependencyRoots:
    """一次依赖解析的结论：只读根 + 缺失 + 被拒。"""

    roots: tuple[Path, ...] = ()
    missing: tuple[str, ...] = ()
    rejected: tuple[str, ...] = ()
    incompatible: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """可放行 ⇒ 依赖齐全且无逃逸/非法项。**空集合不判红**：没声明依赖是正常形态。"""
        return not self.missing and not self.rejected and not self.incompatible

    def reason(self) -> str:
        """拒载原因（可直接进错误台账）。"""
        parts: list[str] = []
        if self.missing:
            parts.append("未安装: " + ", ".join(self.missing))
        if self.rejected:
            parts.append("依赖名非法或解析后逃逸允许目录: " + ", ".join(self.rejected))
        if self.incompatible:
            parts.append("版本不满足: " + "；".join(self.incompatible))
        return "；".join(parts)


def allowed_bases() -> tuple[Path, ...]:
    """允许的 base：宿主解释器实际会读的那些已解析目录。

    为什么用 `sys.path` 而不是 `sysconfig`：`plugin_unix_enforcement._standard_library_roots`
    已经论证过 `sysconfig.get_paths()` 在托管 CI 上会塌成 `/usr` 这类宽前缀。
    这里同理 —— 允许集合必须是「宿主这一个解释器真的会 import 的地方」。
    """
    bases: list[Path] = []
    for value in (*sys.path, sys.prefix, sys.base_prefix):
        if not value:
            continue
        try:
            candidate = Path(value).resolve()
        except OSError:
            continue
        if candidate.is_dir() and candidate not in bases:
            bases.append(candidate)
    return tuple(bases)


def _within(path: Path, bases: Sequence[Path]) -> bool:
    return any(path == base or path.is_relative_to(base) for base in bases)


def _entry_path(spec: Any) -> Path | None:
    """从 spec 取「包目录或模块文件」；内建/冻结模块返回 None（无需导入根）。"""
    locations = getattr(spec, "submodule_search_locations", None)
    if locations:
        for item in locations:
            if item:
                return Path(item)
    origin = getattr(spec, "origin", None)
    if origin and origin not in ("built-in", "frozen", "namespace"):
        return Path(origin)
    return None


def resolve_dependency_roots(
    dependencies: Any,
    *,
    bases: Sequence[Path] | None = None,
    finder: Callable[[str], Any] | None = None,
) -> DependencyRoots:
    """把声明依赖解析成**只读导入根**。

    Args:
        dependencies: manifest 的 `dependencies`（dict 条目或裸字符串条目）。
        bases: 允许的 base；缺省取 :func:`allowed_bases`。
        finder: 探测函数；缺省 `importlib.util.find_spec`（测试可注入以构造逃逸）。

    Returns:
        :class:`DependencyRoots`。`ok` 为假时调用方必须拒载。
    """
    declared = declared_dependencies(dependencies)
    if not declared:
        # No dependency means no capability to grant. Do not stat the entire
        # interpreter path for every installed zero-dependency contract-2 plugin.
        return DependencyRoots()
    base_roots = tuple(bases) if bases is not None else allowed_bases()
    locate = finder if finder is not None else find_spec
    roots: list[Path] = []
    missing: list[str] = []
    rejected: list[str] = []
    incompatible: list[str] = []
    for dep in declared:
        name = dep.name
        candidates = [item for item in import_name_candidates(name) if _MODULE_NAME_RE.fullmatch(item)]
        if not candidates:
            # 形如 ".." / "a/b" / 含控制字符：连探测都不允许做，直接拒。
            rejected.append(name)
            continue
        located: Any | None = None
        for candidate in candidates:
            try:
                located = locate(candidate)
            except Exception:  # noqa: BLE001 - 探测失败按「找不到」处理，不让加载链崩
                located = None
            if located is not None:
                break
        if located is None:
            missing.append(name)
            continue
        entry = _entry_path(located)
        if entry is None:
            if issue := distribution_version_issue(dep, None):
                incompatible.append(issue)
            continue  # 内建/冻结模块：宿主解释器自带，不需要额外读根
        try:
            resolved_entry = entry.resolve()
            root = resolved_entry.parent
        except OSError:
            rejected.append(name)
            continue
        # 包目录本身与它的父目录都要在允许集合内：
        # 只校验父目录的话，site-packages 里一个指向外部的符号链接会跟着根一起被授权。
        if not root.is_dir() or not _within(resolved_entry, base_roots) or not _within(root, base_roots):
            rejected.append(name)
            continue
        if issue := distribution_version_issue(dep, root):
            incompatible.append(issue)
            continue
        if root not in roots:
            roots.append(root)
    return DependencyRoots(tuple(roots), tuple(missing), tuple(rejected), tuple(incompatible))
