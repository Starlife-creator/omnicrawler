"""Both public execution paths must hash every file once, on every use."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from collections import Counter
from pathlib import Path

import pytest

from omnicrawler.cli._handlers import _run_component_in_subprocess
from omnicrawler.services import component_runner as runner


def _package(root: Path, kind: str) -> tuple[dict, list[Path]]:
    entry = {"name": "count-fixture", "version": "1.0", "runner": kind}
    note = root / "sample.txt"
    note.write_text("sample", encoding="utf-8")
    if kind == "native":
        executable = root / ("probe.cmd" if os.name == "nt" else "probe")
        # This worker-owned count must not replace the independently computed host count.
        answer = '{"ok":true,"files_checked":999}'
        content = f"@echo off\necho {answer}\n" if os.name == "nt" else f"#!/bin/sh\necho '{answer}'\n"
        executable.write_text(content, encoding="ascii")
        if os.name != "nt":
            executable.chmod(0o700)
        entry.update(path=executable.name, engine="native")
    else:
        executable = root / "site-packages" / "count_fixture" / "__init__.py"
        executable.parent.mkdir(parents=True)
        executable.write_text('__version__ = "1.0"\n', encoding="ascii")
        entry.update(entry=executable.relative_to(root).as_posix(), engine="generic")
    header = root / "entry.json"
    header.write_text(json.dumps(entry), encoding="utf-8")
    files = [header, executable, note]
    hashes = {f.relative_to(root).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest() for f in files}
    (root / "component.json").write_text(json.dumps({"files": hashes}), encoding="utf-8")
    return entry, files


@pytest.mark.parametrize("kind", ["worker-wheelpack", "native"])
@pytest.mark.parametrize("route", ["cli", "api"])
def test_verify_once_per_launch_and_recheck_changes(tmp_path, monkeypatch, capsys, kind, route):
    entry, files = _package(tmp_path, kind)
    real_hash = runner._sha256
    real_launch = runner.subprocess.run
    hashed: Counter[Path] = Counter()
    launched = []

    def record_hash(path):
        hashed[path] += 1
        return real_hash(path)

    def record_launch(*args, **kwargs):
        if route == "cli":
            # Text users see progress before waiting on the worker, never a self-reported version.
            assert "正在校验并启动组件…" in capsys.readouterr().out
        launched.append(dict(hashed))
        return real_launch(*args, **kwargs)

    monkeypatch.setattr(runner, "_sha256", record_hash)
    monkeypatch.setattr(runner.subprocess, "run", record_launch)

    def invoke():
        if route == "cli":
            args = argparse.Namespace(component_dir=str(tmp_path), payload="{}", json_output=False)
            _run_component_in_subprocess(args)
        elif kind == "native":
            assert runner.run_native_component(runner.build_native_spec(tmp_path, entry), {})["ok"]
        else:
            assert runner.run_component(runner.build_wheelpack_spec(tmp_path), {})["ok"]

    invoke()
    expected = {f.resolve(): 1 for f in files}
    assert hashed == expected
    assert launched == [expected]  # Fully verified before the real process starts.
    if route == "cli":
        assert f"已校验文件：{len(files)} 个" in capsys.readouterr().out

    # Change a harmless data file after one successful use: no cached trust between calls.
    (tmp_path / "sample.txt").write_text("updated", encoding="utf-8")
    with pytest.raises(SystemExit if route == "cli" else runner.ComponentRunnerError, match="哈希不符"):
        invoke()
    assert launched == [expected]


def test_global_json_cli_does_not_emit_text_progress(tmp_path, capsys):
    from omnicrawler.cli._main import main

    _package(tmp_path, "worker-wheelpack")
    main(["components", "run", "--component-dir", str(tmp_path), "--json"])
    rendered = capsys.readouterr().out
    assert "正在校验并启动组件" not in rendered
    assert json.loads(rendered)["ok"] is True


def test_component_json_output_keeps_only_the_worker_result(tmp_path, capsys):
    _package(tmp_path, "worker-wheelpack")
    _run_component_in_subprocess(argparse.Namespace(component_dir=str(tmp_path), payload="{}", json_output=True))
    rendered = capsys.readouterr().out
    assert "正在校验并启动组件" not in rendered
    assert json.loads(rendered)["module"] == "count_fixture"
