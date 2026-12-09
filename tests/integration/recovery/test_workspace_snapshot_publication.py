import errno
import json
import sys
import zipfile
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.state import StateStore


@pytest.mark.parametrize("phase", ["write", "close"])
def test_cli_only_publishes_finished_workspace_snapshots(tmp_path, monkeypatch, capsys, phase):
    config = tmp_path / "task.yaml"
    original = b"project: {name: before, root: ., workspace: work}\nsource: {kind: file, local_files: [fixture.txt]}\n"
    config.write_bytes(original)
    (tmp_path / "fixture.txt").write_text("local fixture", encoding="utf-8")
    database = tmp_path / "work" / "state.sqlite3"
    with StateStore(database) as state:
        saved_run = state.start_run("before", str(config))

    monkeypatch.setattr(sys, "argv", ["omnicrawler", "--json", "workspace", "snapshot", "--config", str(config)])
    main()
    previous = Path(json.loads(capsys.readouterr().out)["snapshot"])
    saved = previous.read_bytes()
    config.write_bytes(original.replace(b"before", b"after"))
    with StateStore(database) as state:
        state.start_run("after", str(config))

    visible_at_failure = []

    operation = getattr(zipfile.ZipFile, phase)

    def disk_full(archive, *args, **kwargs):
        was_writing = archive.fp is not None and archive.mode == "w"
        operation(archive, *args, **kwargs)
        if was_writing:
            visible_at_failure.append(set(previous.parent.glob("*.zip")))
            raise OSError(errno.ENOSPC, "fixture disk full")

    with monkeypatch.context() as patch:
        patch.setattr(zipfile.ZipFile, phase, disk_full)
        with pytest.raises(SystemExit) as stopped:
            main()

    assert stopped.value.code == 1
    assert json.loads(capsys.readouterr().out)["error"]["type"] == "OSError"
    assert visible_at_failure == [{previous}]
    assert set(previous.parent.iterdir()) == {previous}
    assert previous.read_bytes() == saved
    assert config.read_bytes() == original.replace(b"before", b"after")

    monkeypatch.setattr(sys, "argv", ["omnicrawler", "--json", "workspace", "rollback", "--apply",
                                      "--config", str(config), "--target", str(previous)])
    main()
    assert json.loads(capsys.readouterr().out)["restored"] == str(previous)
    assert config.read_bytes() == original
    with StateStore(database) as state:
        assert [row["run_id"] for row in state.rows("SELECT run_id FROM runs")] == [saved_run]


@pytest.mark.parametrize("phase", ["write", "close"])
def test_cli_config_archive_publishes_only_after_zip_is_closed(tmp_path, monkeypatch, capsys, phase):
    import hashlib

    config = tmp_path / "task.yaml"
    original = b"project: {name: before, root: ., workspace: work}\nsource: {kind: file, local_files: [fixture.txt]}\n"
    changed = original.replace(b"before", b"after")
    config.write_bytes(original)
    (tmp_path / "fixture.txt").write_bytes(b"local fixture")
    target = tmp_path / "deliver" / "task.zip"
    monkeypatch.setattr(sys, "argv", [
        "omnicrawler", "--json", "workspace", "package", "--kind", "config", "-c", str(config), "--target", str(target),
    ])

    def check_zip(expected):
        main()
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
        with zipfile.ZipFile(target) as archive:
            assert archive.read("project/config.yaml") == expected
            manifest = json.loads(archive.read("omnicrawler-package.json"))
            assert manifest["files"] == {"project/config.yaml": hashlib.sha256(expected).hexdigest()}

    check_zip(original)
    previous = target.read_bytes()
    config.write_bytes(changed)
    method = "writestr" if phase == "write" else "close"
    operation = getattr(zipfile.ZipFile, method)

    def interrupted(archive, *args, **kwargs):
        writing = archive.fp is not None and archive.mode == "w"
        result = operation(archive, *args, **kwargs)
        if writing:
            raise OSError(errno.ENOSPC, "fixture disk full")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(zipfile.ZipFile, method, interrupted)
        with pytest.raises(SystemExit) as stopped:
            main()
    assert stopped.value.code == 1
    assert json.loads(capsys.readouterr().out)["error"]["type"] == "OSError"
    assert target.read_bytes() == previous
    assert list(target.parent.iterdir()) == [target]
    assert config.read_bytes() == changed
    check_zip(changed)
