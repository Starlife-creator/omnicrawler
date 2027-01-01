"""Bridge project plugin ``before_fetch`` advice into monitor revisits."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..core.models import CrawlRequest
from ..state import StateStore
from .plugin_advice import choose_fetch_advice


def build_plugin_revisit_advisor(
    config: Any,
) -> tuple[Callable[[str], dict[str, str] | None], Callable[[], None]]:
    """Return an advisor using the project plugin registry and a closer.

    The monitor only consults this advisor for adaptive objects with a verified
    baseline and validators.  Plugin load/hook errors stay advisory: the change
    detector keeps its normal revisit behavior when no advice is available.
    """
    from ..pipeline import build_registry

    registry = build_registry(config)
    workspace = Path(config.workspace)
    state = StateStore(workspace / "state.sqlite3")
    pipeline = SimpleNamespace(config=config, state=state)

    def advise(url: str) -> dict[str, str] | None:
        request = CrawlRequest(url=url, kind="page")
        results = registry.emit(
            "before_fetch",
            fail_open=True,
            pipeline=pipeline,
            run_id="monitor-revisit",
            request=request,
        )
        return choose_fetch_advice(results)

    def close() -> None:
        try:
            registry.close()
        finally:
            state.close()

    return advise, close
