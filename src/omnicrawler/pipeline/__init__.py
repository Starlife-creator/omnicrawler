"""Pipeline 子包：编排整个采集→解析→质控→导出流程。

``Pipeline`` 是九阶段流程编排器，``build_registry`` 构建组件注册表。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .core import Pipeline, PipelineDependencies
    from .registry import build_registry, close_failed_registry

__all__ = ["Pipeline", "PipelineDependencies", "build_registry", "close_failed_registry"]


def __getattr__(name: str) -> Any:
    # Discovery tools can import build_registry (or a leaf, e.g. exporters)
    # without constructing the entire orchestration module tree. Expose the
    # original classes/functions, never wrappers that change identity/signatures.
    if name in {"build_registry", "close_failed_registry"}:
        from . import registry

        result: Any = getattr(registry, name)
    elif name in {"Pipeline", "PipelineDependencies"}:
        from . import core

        result = getattr(core, name)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = result
    return result


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
