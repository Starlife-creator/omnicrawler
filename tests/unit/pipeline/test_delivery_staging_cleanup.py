"""Benign, offline regression coverage for this delivery's staging-directory lifecycle."""
from __future__ import annotations

import errno
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnicrawler.pipeline import exporters


def _workspace(tmp_path):
    config = SimpleNamespace(workspace=tmp_path / "work")
    out = config.workspace / "output"
    out.mkdir(parents=True)
    previous = out / "previous.jsonl"
    previous.write_bytes(b"previous delivery\n")
    return config, previous


def _failure(code, filename=None):
    err = errno.ENOTEMPTY if code == 145 else errno.EACCES
    exc = OSError(err, "cleanup refused", str(filename)) if filename else OSError(err, "cleanup refused")
    if code is not None:
        setattr(exc, "winerror", code)  # noqa: B010 - Windows 专属属性；mypy 按 platform="linux" 分析
    return exc


@pytest.mark.parametrize("code", [145, 32, None])
def test_transient_windows_refusal_cleans_only_current_generation(tmp_path, monkeypatch, code):
    config, previous = _workspace(tmp_path)
    sibling = previous.parent / ".delivery-older"
    sibling.mkdir()
    (sibling / "keep").write_bytes(b"recoverable")
    attempts: list[Path] = []
    waits: list[float] = []
    real = exporters._RMTREE

    def stage(config, state, run_id, final, path):
        (path / "temporary").write_bytes(b"temp")
        (final / "current").write_bytes(b"new output")
        return {"records": 1}

    def remove(path):
        attempts.append(path)
        if len(attempts) == 1:
            if code is None:
                raise OSError(errno.ENOTEMPTY, "directory not empty")
            raise _failure(code)
        return real(path)

    monkeypatch.setattr(exporters, "_WINDOWS_STAGE_CLEANUP", True)
    monkeypatch.setattr(exporters, "sleep", waits.append)
    monkeypatch.setattr(exporters, "_stage_delivery", stage)
    monkeypatch.setattr(exporters, "_RMTREE", remove)
    assert exporters._export_delivery(config, None) == {"records": 1}
    target = attempts[0]
    assert attempts == [target, target] and waits == [0.05]
    assert target.parent == previous.parent and target.name.startswith(".delivery-")
    assert not target.exists() and (previous.parent / "current").read_bytes() == b"new output"
    assert previous.read_bytes() == b"previous delivery\n" and (sibling / "keep").read_bytes() == b"recoverable"


@pytest.mark.parametrize(("windows", "code", "expected_waits"), [
    (True, 145, [0.05, 0.10]), (True, 5, []), (True, None, []), (False, 145, []), (False, 32, []),
])
def test_permanent_or_unrelated_cleanup_failure_remains_visible(tmp_path, monkeypatch, windows, code, expected_waits):
    config, previous = _workspace(tmp_path)
    attempts: list[Path] = []
    waits: list[float] = []
    error = _failure(code, tmp_path / "private-absolute-name")

    def finished(config, state, run_id, final, stage):
        (final / "current").write_bytes(b"new output")
        return {"records": 1}

    def fail(path):
        attempts.append(path)
        raise error

    monkeypatch.setattr(exporters, "_WINDOWS_STAGE_CLEANUP", windows)
    monkeypatch.setattr(exporters, "sleep", waits.append)
    monkeypatch.setattr(exporters, "_stage_delivery", finished)
    monkeypatch.setattr(exporters, "_RMTREE", fail)
    with pytest.raises(OSError) as caught:
        exporters._export_delivery(config, None)
    assert type(caught.value) is type(error) and caught.value.errno == error.errno
    assert getattr(caught.value, "winerror", None) == getattr(error, "winerror", None)
    assert "交付输出已生成" in str(caught.value) and attempts[0].name in str(caught.value)
    assert error.filename == str(tmp_path / "private-absolute-name") and "private-absolute-name" in str(error)
    assert caught.value.filename is None and tmp_path.name not in str(caught.value)
    assert "private-absolute-name" not in str(caught.value)
    assert waits == expected_waits and attempts == [attempts[0]] * (1 + len(waits))
    assert (previous.parent / "current").read_bytes() == b"new output" and previous.read_bytes() == b"previous delivery\n"


def test_primary_error_not_hidden_when_cleanup_also_fails(tmp_path, monkeypatch, caplog):
    config, previous = _workspace(tmp_path)
    primary = ValueError("unavailable output")

    def fail_stage(config, state, run_id, final, path):
        raise primary

    def fail_cleanup(path):
        raise PermissionError(errno.EACCES, "permanent")

    monkeypatch.setattr(exporters, "_stage_delivery", fail_stage)
    monkeypatch.setattr(exporters, "_RMTREE", fail_cleanup)
    with pytest.raises(ValueError, match="unavailable output") as caught:
        exporters._export_delivery(config, None)
    assert caught.value is primary and len(primary.__notes__) == 1
    assert ".delivery-" in primary.__notes__[0] and "未清理" in caplog.text
    assert "输出已生成" not in caplog.text and previous.read_bytes() == b"previous delivery\n"


def test_rollback_recovery_generation_is_never_cleaned(tmp_path, monkeypatch):
    config, previous = _workspace(tmp_path)
    retained = []
    error = exporters._DeliveryRecoveryError("recoverable generation")

    def failed_rollback(config, state, run_id, final, stage):
        retained.append(stage)
        (stage / "old").write_bytes(b"original")
        raise error

    monkeypatch.setattr(exporters, "_stage_delivery", failed_rollback)
    monkeypatch.setattr(exporters, "_RMTREE", lambda path: pytest.fail("must not clean recovery generation"))
    with pytest.raises(exporters._DeliveryRecoveryError) as caught:
        exporters._export_delivery(config, None)
    assert caught.value is error and (retained[0] / "old").read_bytes() == b"original"
    assert previous.read_bytes() == b"previous delivery\n"


def test_retry_refuses_a_different_directory_at_the_same_location(tmp_path, monkeypatch):
    final = tmp_path.resolve()
    stage = final / ".delivery-original"
    stage.mkdir()
    identity = stage.lstat()
    moved = final / "saved"
    calls = []

    def fail_once(path):
        calls.append(path)
        raise _failure(145)

    def replace_during_wait(delay):
        assert delay == 0.05
        stage.rename(moved)
        stage.mkdir()
        (stage / "keep").write_bytes(b"different directory")

    monkeypatch.setattr(exporters, "_WINDOWS_STAGE_CLEANUP", True)
    monkeypatch.setattr(exporters, "sleep", replace_during_wait)
    monkeypatch.setattr(exporters, "_RMTREE", fail_once)
    with pytest.raises(OSError, match="已变更"):
        exporters._remove_delivery_stage(final, stage, identity)
    assert calls == [stage] and moved.is_dir() and (stage / "keep").read_bytes() == b"different directory"


@pytest.mark.skipif(os.name != "nt", reason="exercises genuine Windows delete/share behavior")
def test_real_windows_open_file_released_between_attempts(tmp_path, monkeypatch):
    final = tmp_path.resolve()
    stage = final / ".delivery-held"
    stage.mkdir()
    item = stage / "temporary.txt"
    item.write_text("held", encoding="utf-8")
    observed = []
    waits = []
    real = exporters._RMTREE

    def remove(path):
        try:
            return real(path)
        except OSError as exc:
            observed.append(getattr(exc, "winerror", None))
            raise

    with item.open("rb") as handle:
        def release(delay):
            waits.append(delay)
            handle.close()

        monkeypatch.setattr(exporters, "sleep", release)
        monkeypatch.setattr(exporters, "_RMTREE", remove)
        exporters._remove_delivery_stage(final, stage, stage.lstat())
    assert observed == [32] and waits == [0.05] and not stage.exists()


@pytest.mark.skipif(os.name != "nt", reason="exercises genuine Windows directory-not-empty behavior")
def test_real_windows_late_temporary_file_requires_second_pass(tmp_path, monkeypatch):
    final = tmp_path.resolve()
    stage = final / ".delivery-late-file"
    stage.mkdir()
    identity = stage.lstat()
    observed: list[int | None] = []
    waits: list[float] = []
    real_rmdir = os.rmdir

    def late_write(path, *args, **kwargs):
        if Path(path) != stage or observed:
            return real_rmdir(path, *args, **kwargs)
        # Emulate a finishing producer between traversal and the final rmdir.
        (stage / "late.tmp").write_bytes(b"temporary")
        try:
            return real_rmdir(path, *args, **kwargs)
        except OSError as exc:
            observed.append(getattr(exc, "winerror", None))
            raise

    monkeypatch.setattr(exporters, "sleep", waits.append)
    monkeypatch.setattr(os, "rmdir", late_write)
    exporters._remove_delivery_stage(final, stage, identity)
    assert observed == [145] and waits == [0.05] and not stage.exists()


def test_stage_cleanup_seam_leaves_global_shutil_untouched(tmp_path, monkeypatch):
    """★ 反向断言：桩只落在 ``exporters`` 的接缝上，进程级 ``shutil.rmtree`` 必须原样未动。

    2026-12-09 Windows CI 实测：桩原先打在 ``exporters.shutil`` 上（= 全局模块），
    ``tests/unit/conftest.py`` 收尾的 ``remove_work_dir()``（``ignore_errors=True``）
    拿到不认该参数的假实现 ⇒ 12 条「ERROR at teardown」。把接缝改回全局替换即红。
    """
    original = shutil.rmtree
    removed = []

    def remove(path):
        removed.append(path)
        return original(path)

    final = tmp_path.resolve()
    stage = final / ".delivery-seam"
    stage.mkdir()
    (stage / "item").write_bytes(b"payload")
    monkeypatch.setattr(exporters, "_RMTREE", remove)
    exporters._remove_delivery_stage(final, stage, stage.lstat())
    assert removed == [stage] and not stage.exists()
    assert shutil.rmtree is original, "测试不得替换全局 shutil.rmtree（会污染收尾清理）"
