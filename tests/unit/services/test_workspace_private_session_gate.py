"""Owned package should refuse a dedicated browser login snapshot, not ordinary inputs."""
from pathlib import Path
from zipfile import ZipFile

from omnicrawler.core.config import AppConfig
from omnicrawler.fetching.session_state import storage_state_path
from omnicrawler.services.workspace import WorkspaceManager


def test_complete_workspace_refuses_only_canonical_browser_session_state(tmp_path: Path):
    workspace = tmp_path / "work"
    config_path = tmp_path / "source.yaml"
    raw_config = (
        "project: {name: owned, workspace: work}\n"
        "source: {kind: file, local_root: work/raw, local_files: [data.json]}\n"
        "auth:\n  api_key: secret://owned_placeholder\n"
    ).encode()
    config_path.write_bytes(raw_config)
    config = AppConfig(config_path, tmp_path, {"project": {"name": "owned"}}, workspace)
    manager = WorkspaceManager(config)
    manager.initialize()

    state = storage_state_path(workspace, "owned-fixture|")
    state.parent.mkdir()
    same_name_in_input = workspace / "raw" / state.name
    ordinary_example = workspace / "raw" / ".env.example"
    ordinary_hidden = workspace / "raw" / ".keep"
    ordinary_input = workspace / "raw" / "data.json"
    ordinary_history = workspace / "output" / "history.csv"
    ordinary_sessions_note = state.parent / "preview.playwright.json"
    for path in (same_name_in_input, ordinary_example, ordinary_hidden, ordinary_input,
                 ordinary_history, ordinary_sessions_note):
        path.write_bytes(b"owned inert ordinary bytes")
    directory = storage_state_path(workspace, "owned-directory|")
    directory.mkdir()
    inside_directory = directory / "ordinary.txt"
    inside_directory.write_bytes(b"owned inert nested input")

    package = tmp_path / "prior-significant.zip"
    manager.package(package, kind="complete")
    with ZipFile(package) as archive:
        assert archive.read("project/config.yaml") == raw_config  # original refs, no resolved values
        for path in (same_name_in_input, ordinary_example, ordinary_hidden, ordinary_input,
                     ordinary_history, ordinary_sessions_note, inside_directory):
            assert archive.read(f"project/workspace/{path.relative_to(workspace).as_posix()}") == b"owned inert " + (
                b"nested input" if path == inside_directory else b"ordinary bytes"
            )
    saved = (package.read_bytes(), package.stat().st_mtime_ns)
    # This is a non-authentic filename sentinel, not cookies, browser state or a credential value.
    state.touch()
    state_stamp = state.stat().st_mtime_ns
    witness_member = f"project/workspace/{state.relative_to(workspace).as_posix()}"
    before_paths = set(tmp_path.iterdir())

    prospective = tmp_path / "uncreated-parent" / "never.zip"
    for kind, target in (("complete", package), ("full", prospective)):
        try:
            manager.package(target, kind=kind)
        except ValueError as error:
            assert str(error) == "工作区含本机浏览器登录会话快照，未生成迁移包。请从不含登录会话的工作区副本打包，并在目标上重新登录。"
            assert state.name not in str(error) and str(workspace) not in str(error)
        else:
            with ZipFile(target) as archive:
                assert witness_member in archive.namelist()
            raise AssertionError("old package included canonical browser-session sentinel")
        assert (package.read_bytes(), package.stat().st_mtime_ns) == saved
        assert state.is_file() and state.stat().st_mtime_ns == state_stamp and state.stat().st_size == 0
        assert set(tmp_path.iterdir()) == before_paths
        assert not prospective.parent.exists()



def test_complete_workspace_refuses_orphaned_browser_session_write(tmp_path: Path):
    workspace = tmp_path / "work"
    config_path = tmp_path / "source.yaml"
    config_path.write_bytes(b"project: {name: owned, workspace: work}\n")
    manager = WorkspaceManager(AppConfig(config_path, tmp_path, {"project": {"name": "owned"}}, workspace))
    manager.initialize()
    state = storage_state_path(workspace, "owned-orphan|")
    state.parent.mkdir()
    # A zero-byte stand-in for an orphan named by the real writer, not a crash simulation.
    orphan = state.with_name(f".{state.name}.stg_12ab")
    nearby = state.with_name(f".{state.name}.documentation")
    example = workspace / "raw" / ".env.example"
    hidden = workspace / "raw" / ".keep"
    ordinary = workspace / "raw" / orphan.name
    for path in (nearby, example, hidden, ordinary):
        path.write_bytes(b"ordinary owned input")
    target = tmp_path / "prior-owned.zip"
    manager.package(target, kind="complete")
    with ZipFile(target) as archive:
        for path in (nearby, example, hidden, ordinary):
            assert archive.read(f"project/workspace/{path.relative_to(workspace).as_posix()}") == b"ordinary owned input"
    before = (target.read_bytes(), target.stat().st_mtime_ns)

    orphan.touch()
    assert not state.exists()
    orphan_stat = orphan.stat()
    try:
        manager.package(target, kind="complete")
    except ValueError as error:
        assert "本机浏览器登录会话快照" in str(error)
        assert orphan.name not in str(error) and str(workspace) not in str(error)
    else:
        member = f"project/workspace/{orphan.relative_to(workspace).as_posix()}"
        with ZipFile(target) as archive:
            assert member in archive.namelist()
        raise AssertionError("v1 package included browser-session write-stage sentinel")
    assert (target.read_bytes(), target.stat().st_mtime_ns) == before
    assert orphan.stat().st_size == orphan_stat.st_size == 0
    assert orphan.stat().st_mtime_ns == orphan_stat.st_mtime_ns
    assert not state.exists()
