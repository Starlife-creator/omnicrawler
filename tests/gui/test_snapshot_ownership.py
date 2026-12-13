"""Snapshot write failures must never delete a previous file."""
from __future__ import annotations

import os
from unittest.mock import Mock

import pytest
import yaml

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets")
from PySide6.QtWidgets import QApplication

from omnicrawler.gui.core.config_model import CrawlConfig
from omnicrawler.gui.runner import worker_task_runner as worker


@pytest.mark.parametrize("case", ["formal", "write_error", "new_start_error"])
def test_snapshot_cleanup_only_after_creating_a_new_file(tmp_path, monkeypatch, case):
    app = QApplication.instance() or QApplication([])
    runner = worker.WorkerTaskRunner(project_root=tmp_path)
    cfg = CrawlConfig(project_name="snap", created_at="2026-01-02T03:04:05", seed_urls=["https://example.invalid/"])
    path = tmp_path / "configs" / "snap_2026-01-02_03-04-05.yaml"
    path.parent.mkdir()
    content = {"project": {"name": "old"}}
    if case == "formal":
        content["template"] = {"acceptance_reference": {"kind": "formal_rest_cursor_v1"}}
    original = yaml.safe_dump(content).encode()
    if case != "new_start_error":
        path.write_bytes(original)
    if case == "write_error":
        monkeypatch.setattr(worker, "save_yaml", Mock(side_effect=OSError("write failed")))
    begin = Mock(side_effect=RuntimeError("start failed"))
    monkeypatch.setattr(runner._backend, "start", begin)
    assert not runner.start(cfg)
    assert runner.config_path is None
    if case == "new_start_error":
        begin.assert_called_once_with(path)
        assert not path.exists()
    else:
        begin.assert_not_called()
        assert path.read_bytes() == original
    app.processEvents()
