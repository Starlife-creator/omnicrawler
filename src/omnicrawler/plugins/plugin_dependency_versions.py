"""Match ordinary Python dependencies against the worker's selected import root.

A component receipt is not Python distribution metadata. Never import a plugin's
dependency to get its version or search the whole host when a root was selected.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from importlib.metadata import Distribution
from pathlib import Path
from typing import Any

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

# Names used in PLUGIN_METADATA refer to imports; pip and metadata use distributions.
_DISTRIBUTIONS = {"yaml": "PyYAML", "PIL": "Pillow", "bs4": "beautifulsoup4", "sklearn": "scikit-learn"}
_MARKET_RANGE = re.compile(r"([~^])(\d+(?:\.\d+){0,2})(?:-([\w.-]+))?")


def _specifier(text: str) -> str:
    """Translate market-only '^', '~' and bare pins into constrained Python specs."""
    clauses: list[str] = []
    for part in text.split(","):
        part = part.strip()
        shorthand = _MARKET_RANGE.fullmatch(part)
        if shorthand:
            operator, release, _ = shorthand.groups()
            nums = [int(x) for x in release.split(".")]
            # A truncated caret range may not restrict absent coordinates.
            index = min(1, len(nums) - 1) if operator == "~" else next(
                (i for i, value in enumerate(nums) if value), len(nums) - 1
            )
            upper = ".".join(map(str, [*nums[:index], nums[index] + 1]))
            clauses.extend((">=" + part[1:], "<" + upper))
        elif part and part[0].isdigit():
            clauses.append("==" + part)
        elif not part:
            raise InvalidSpecifier("empty clause")
        else:
            clauses.append(part)
    normalized = ",".join(clauses)
    SpecifierSet(normalized)  # Validate before exposing a pip requirement.
    return normalized


@dataclass(frozen=True, slots=True)
class PythonDependency:
    name: str
    constraint: str = ""

    @property
    def distribution(self) -> str:
        return _DISTRIBUTIONS.get(self.name, self.name)

    @property
    def requirement(self) -> str:
        return self.distribution + (_specifier(self.constraint) if self.constraint else "")


def declared_dependencies(values: Any) -> list[PythonDependency]:
    if not isinstance(values, (list, tuple)):
        return []
    result: list[PythonDependency] = []
    for item in values:
        name = item.get("name") if isinstance(item, dict) else item
        constraint = str(item.get("version", "")).strip() if isinstance(item, dict) else ""
        if isinstance(name, str) and name.strip():
            result.append(PythonDependency(name.strip(), constraint))
    return result


def distribution_version_issue(dep: PythonDependency, import_root: Path | None) -> str:
    if not dep.constraint:
        return ""
    expected = f"{dep.distribution} {dep.constraint}"
    try:
        spec = SpecifierSet(_specifier(dep.constraint))
    except (InvalidSpecifier, ValueError):
        return f"{expected}：声明的版本约束无效"
    # Select metadata *only* from the same directory we would give the worker.
    # A metadata-only copy on a different sys.path entry must not validate it.
    try:
        versions = {
            dist.version for dist in Distribution.discover(name=dep.distribution, path=[str(import_root)])
        } if import_root is not None else set()
        if len(versions) == 1:
            version = versions.pop()
            if version and spec.contains(Version(version)):
                return ""
            if version:
                return f"{expected}：当前解释器选中的版本为 {version}"
    except (InvalidVersion, ValueError, OSError, TypeError):
        pass
    return f"{expected}：无法在实际导入根确认唯一的发行版本"


def import_root_of(spec: Any) -> Path | None:
    locations = getattr(spec, "submodule_search_locations", None)
    if locations:
        for item in locations:
            if item:
                return Path(item).resolve().parent
    origin = getattr(spec, "origin", None)
    if origin and origin not in ("built-in", "frozen", "namespace"):
        return Path(origin).resolve().parent
    return None


def import_name_candidates(name: str) -> tuple[str, ...]:
    """把声明的依赖名归一成**可探测的模块名候选**。

    生态约定写 import 名（``httpx``/``yaml``/``openpyxl``），但分发名（``PyYAML``、
    ``scikit-learn``）也时有出现 ⇒ 返回多个候选，**全部探测不到**才算缺失（避免误报）。
    """
    raw = name.strip()
    if not raw:
        return ()
    candidates = [raw, raw.replace("-", "_")]
    if raw.isupper() or any(char.isupper() for char in raw):
        candidates.append(raw.lower())
    return tuple(dict.fromkeys(item for item in candidates if item))
