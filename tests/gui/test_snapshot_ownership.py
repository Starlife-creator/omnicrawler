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
def test_failed_start_keeps_published_snapshot_and_never_replaces_existing_data(tmp_path, monkeypatch, case):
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
        assert path.is_file() and yaml.safe_load(path.read_bytes())["project"]["name"] == "snap"
        assert list(path.parent.iterdir()) == [path]
        assert not runner.is_running
    else:
        begin.assert_not_called()
        assert path.read_bytes() == original
    app.processEvents()


def _case(tmp_path):
    runner = worker.WorkerTaskRunner(project_root=tmp_path)
    source = tmp_path / "input.json"
    source.write_bytes(b'{"items":[{"id":"K13"}]}')
    config = CrawlConfig(project_name="round", created_at="2026-01-02T03:04:05",
                         workspace=str(tmp_path / "work"), seed_urls=[source.as_uri()], source_kind="file")
    config.passthrough["source"] = {
        "kind": "file", "local_root": str(tmp_path), "local_files": [source.name],
    }
    config.passthrough["extract"] = {"mode": "json", "item_path": "$.items[*]"}
    path = tmp_path / "configs" / "round_2026-01-02_03-04-05.yaml"
    path.parent.mkdir()
    return runner, config, path


@pytest.mark.parametrize("timing", ["before", "during"])
def test_snapshot_never_overwrites_even_if_a_file_arrives_during_save(qapp, tmp_path, monkeypatch, timing):
    runner, config, original = _case(tmp_path)
    saved = worker.save_yaml
    prior = b"project: {name: old}\n"
    before = []

    def publish_old():
        original.write_bytes(prior)
        before.append(original.stat().st_mtime_ns)

    def serialize(*args, **kwargs):
        if timing == "during":
            publish_old()
        return saved(*args, **kwargs)

    if timing == "before":
        publish_old()
    monkeypatch.setattr(worker, "save_yaml", serialize)
    seen = []

    def reject(path):
        seen.append((path, path.read_bytes()))
        raise RuntimeError("before spawn")

    monkeypatch.setattr(runner._backend, "start", reject)
    assert not runner.start(config)
    assert runner.config_path is None and runner.state == "failed"
    assert len(seen) == 1 and seen[0][0] != original and seen[0][1] != prior
    assert original.read_bytes() == prior and original.stat().st_mtime_ns == before[0]
    assert seen[0][0].read_bytes() == seen[0][1]
    assert set(original.parent.iterdir()) == {original, seen[0][0]}
    assert not runner.is_running and runner._backend.session is None


def test_pre_spawn_rejection_never_deletes_a_replaced_file(qapp, tmp_path, monkeypatch):
    runner, config, original = _case(tmp_path)
    prior = b"project: {name: external}\n"

    def disrupted(path):
        replacement = path.with_suffix(".new")
        replacement.write_bytes(prior)
        replacement.replace(path)
        raise OSError("not launched")

    monkeypatch.setattr(runner._backend, "start", disrupted)
    assert not runner.start(config)
    assert not runner.is_running and original.read_bytes() == prior
