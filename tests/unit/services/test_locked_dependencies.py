"""Runs stop before construction when a required local dependency is not proven."""
from __future__ import annotations

import pytest

from omnicrawler.services.application_service import ApplicationService


def _config(tmp_path):
    path = tmp_path / "task.yaml"
    path.write_text(
        "project: {name: locked, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org/list]}\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("status", ["missing_required", "unverified", "unconfirmed"])
def test_run_blocks_unproven_required_dependencies(tmp_path, monkeypatch, status) -> None:
    import omnicrawler.services.offline_dependency_resolution as odr

    monkeypatch.setattr(odr, "resolve_local_dependencies", lambda config: {
        "dependencies": [{"id": "pin", "kind": "plugin", "status": status,
                         "required": True, "detail": "未证实"}],
    })
    with pytest.raises(ValueError, match="缺少锁定的运行依赖"):
        ApplicationService(_config(tmp_path)).run()


def test_run_keeps_revoked_message(tmp_path, monkeypatch) -> None:
    import omnicrawler.services.offline_dependency_resolution as odr

    monkeypatch.setattr(odr, "resolve_local_dependencies", lambda config: {
        "dependencies": [{"id": "pin", "kind": "plugin", "status": "revoked",
                         "required": True, "detail": "已撤销"}],
    })
    with pytest.raises(ValueError, match="本地已知撤销"):
        ApplicationService(_config(tmp_path)).run()
