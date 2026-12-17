from pathlib import Path
from types import SimpleNamespace

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.pipeline import exporters
from omnicrawler.pipeline.delivery_cutoff import DeliveryCutoff, DeliveryWorkspaceLimitError
from omnicrawler.runtime.resources import ResourceGuard


def test_native_rollback_copy_admits_extra_bytes_only_before_real_copy(tmp_path, monkeypatch):
    names = [Path("records.jsonl"), Path("summary.json")]
    new = {names[0]: b"n" * 8, names[1]: b"N" * 8}
    old = {names[0]: b"a" * 8, names[1]: b"A" * 64}
    copy = exporters.shutil.copy2
    linked = []

    def fixture(name, maximum, minimum=0):
        workspace = tmp_path / name
        final = workspace / "output"
        stage = final / ".owned-stage"
        stage.mkdir(parents=True)
        for path in names:
            (final / path).write_bytes(old[path])
            (stage / path).write_bytes(new[path])
        cfg = AppConfig(workspace / "task.yaml", workspace,
                        {"resources": {"maximum_workspace_bytes": maximum,
                                       "minimum_free_disk_bytes": minimum}}, workspace)
        resources = ResourceGuard(cfg)
        measured = []

        def admit(*args):
            measured.append(args[0] if args else 0)
            return resources.check_workspace_bytes(*args)

        cutoff = DeliveryCutoff(
            state=None, run_id="inert-owned-run",
            control=SimpleNamespace(read=lambda: {"generation": "a" * 32, "stop_requested": False}),
            generation="a" * 32, should_stop=None, workspace_bytes_admission=admit,
        )
        return final, stage, cutoff, measured

    copied = []

    def fallback(_source, _dest):
        raise OSError("owned fixture requests copy instead of hardlink")

    def capture_copy(source, dest):
        copied.append(source.name)
        return copy(source, dest)

    monkeypatch.setattr(exporters.os, "link", fallback)
    monkeypatch.setattr(exporters.shutil, "copy2", capture_copy)
    final, stage, cutoff, measured = fixture("denied", 100)
    before = {path: ((final / path).read_bytes(), (final / path).stat().st_mtime_ns) for path in names}
    with pytest.raises(DeliveryWorkspaceLimitError) as error:
        exporters._publish_delivery(final, stage, names, cutoff=cutoff)
    assert error.value.cutoff is cutoff and measured == [0, 8, 64]
    assert copied == ["records.jsonl"]  # failure before opening the larger old file for copy
    assert {path: ((final / path).read_bytes(), (final / path).stat().st_mtime_ns) for path in names} == before
    assert not any((stage / ".rollback" / path).exists() for path in names)

    copied.clear()
    final, stage, cutoff, measured = fixture("free-denied", 200, minimum=30)

    def available(workspace):
        assert workspace == stage / ".rollback"
        return SimpleNamespace(free=80)

    with monkeypatch.context() as locally:
        locally.setattr(exporters.shutil, "disk_usage", available)
        with pytest.raises(DeliveryWorkspaceLimitError, match="configured free disk reserve"):
            exporters._publish_delivery(final, stage, names, cutoff=cutoff)
    assert copied == ["records.jsonl"] and measured == [0, 8, 64]
    assert {path: (final / path).read_bytes() for path in names} == old

    copied.clear()
    final, stage, cutoff, measured = fixture("accepted", 200)
    exporters._publish_delivery(final, stage, names, cutoff=cutoff)
    assert copied == [path.name for path in names] and measured == [0, 8, 64]
    assert {path: (final / path).read_bytes() for path in names} == new

    copied.clear()
    final, stage, _cutoff, measured = fixture("legacy", 100)
    exporters._publish_delivery(final, stage, names)
    assert copied == [path.name for path in names] and not measured
    assert {path: (final / path).read_bytes() for path in names} == new

    copied.clear()
    def link_succeeds(source, dest):
        # Model the reported success without requiring hardlink support in the runner.
        linked.append(source.name)
        copy(source, dest)

    monkeypatch.setattr(exporters.os, "link", link_succeeds)
    final, stage, cutoff, measured = fixture("hardlink", 200)
    exporters._publish_delivery(final, stage, names, cutoff=cutoff)
    assert linked == [path.name for path in names]
    assert not copied and measured == [0]  # unchanged existing complete-stage check
    assert {path: (final / path).read_bytes() for path in names} == new
