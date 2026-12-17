"""Exact HTTP session files are not portable task data."""
from pathlib import Path
from zipfile import ZipFile

from omnicrawler.core.config import AppConfig
from omnicrawler.services.workspace import WorkspaceManager


def _setup(case: Path, *, setting: str, active: dict):
    case.mkdir()
    source = case / "source.yaml"
    source.write_text(
        "project: {name: owned, workspace: work}\n"
        "auth:\n  api_key: secret://owned_placeholder\n" + setting,
        encoding="utf-8",
    )
    workspace = case / "work"
    manager = WorkspaceManager(AppConfig(
        source, case, {"project": {"name": "owned"}, "session": active}, workspace,
    ))
    manager.initialize()
    folder = workspace / "sessions"
    folder.mkdir()
    return manager, source, folder


def test_only_current_literal_http_jar_and_plaintext_sibling_are_refused(tmp_path: Path):
    name = "owned-http"
    active = {"persist_cookies": True, "name": name}
    manager, source, folder = _setup(
        tmp_path / "active", setting="session: {persist_cookies: true, name: owned-http}\n", active=active,
    )
    example = manager.root / "raw" / ".env.example"
    hidden = manager.root / "raw" / ".keep"
    decoys = (example, hidden, folder / "other.cookies", folder / "other.cookies.plain", folder / "session.json")
    for decoy in decoys:
        decoy.write_bytes(b"ordinary synthetic data")
    target = tmp_path / "prior-safe.zip"
    manager.package(target, kind="complete")
    with ZipFile(target) as archive:
        assert archive.read("project/config.yaml") == source.read_bytes()
        for decoy in decoys:
            assert archive.read(f"project/workspace/{decoy.relative_to(manager.root).as_posix()}") == b"ordinary synthetic data"
    old_target = (target.read_bytes(), target.stat().st_mtime_ns)

    markers = ("owned-http.cookies.plain", "owned-http.cookies")
    for filename in markers:
        marker = folder / filename
        marker.touch()
        stamp = marker.stat().st_mtime_ns
        virgin = tmp_path / "absent-parent" / "must-not-exist.zip"
        for kind, dest in (("complete", target), ("full", virgin)):
            try:
                manager.package(dest, kind=kind)
            except ValueError as error:
                assert "本机 HTTP 登录会话" in str(error)
                assert name not in str(error) and str(manager.root) not in str(error)
            else:
                with ZipFile(dest) as archive:
                    assert f"project/workspace/sessions/{filename}" in archive.namelist()
                raise AssertionError("old package included exact HTTP session sentinel")
            assert (target.read_bytes(), target.stat().st_mtime_ns) == old_target
            assert not virgin.parent.exists()
            assert marker.stat().st_size == 0 and marker.stat().st_mtime_ns == stamp
        marker.unlink()  # only the zero-byte file this test created

    # Existing behavior for disabled, absent, unresolved or inconsistent declarations is not broadened.
    cases = (
        ("disabled", "session: {persist_cookies: false, name: owned-http}\n", {**active, "persist_cookies": False}),
        ("absent", "session: {name: owned-http}\n", active),
        ("unknown", 'session: {persist_cookies: true, name: "${OWNED_SESSION_NAME}"}\n', active),
        ("different", "session: {persist_cookies: true, name: unbound-elsewhere}\n", active),
    )
    for label, setting, runtime in cases:
        mgr, _, folder = _setup(tmp_path / label, setting=setting, active=runtime)
        for filename in markers:
            (folder / filename).touch()
        artifact = tmp_path / f"{label}.zip"
        mgr.package(artifact, kind="complete")
        with ZipFile(artifact) as archive:
            assert all(f"project/workspace/sessions/{filename}" in archive.namelist() for filename in markers)

    from omnicrawler.fetching.session import cookie_session_filename

    assert cookie_session_filename(" ") == "default.cookies"
    assert cookie_session_filename(" known space ") == "known_space.cookies"



def test_complete_workspace_refuses_current_http_replacement_stage_only(tmp_path: Path):
    manager, _, folder = _setup(
        tmp_path / "active",
        setting="session: {persist_cookies: true, name: owned-http}\n",
        active={"persist_cookies": True, "name": "owned-http"},
    )
    decoys = (folder / "other.cookies.tmp", folder / "ordinary.tmp", manager.root / "raw" / "owned-http.cookies.tmp")
    for path in decoys:
        path.write_bytes(b"ordinary inert tmp")
    target = tmp_path / "prior-safe.zip"
    manager.package(target, kind="complete")
    with ZipFile(target) as archive:
        for path in decoys:
            assert archive.read(f"project/workspace/{path.relative_to(manager.root).as_posix()}") == b"ordinary inert tmp"
    before = (target.read_bytes(), target.stat().st_mtime_ns)

    # Empty placeholder for the exact writer name, not a real session or a simulated crash.
    stage = folder / "owned-http.cookies.tmp"
    stage.touch()
    marker_stamp = stage.stat().st_mtime_ns
    assert not (folder / "owned-http.cookies").exists()
    assert not (folder / "owned-http.cookies.plain").exists()
    try:
        manager.package(target, kind="complete")
    except ValueError as error:
        assert "本机 HTTP 登录会话或其暂存文件" in str(error)
        assert stage.name not in str(error) and str(manager.root) not in str(error)
    else:
        with ZipFile(target) as archive:
            assert "project/workspace/sessions/owned-http.cookies.tmp" in archive.namelist()
        raise AssertionError("v1 package included exact HTTP replacement-stage sentinel")
    assert (target.read_bytes(), target.stat().st_mtime_ns) == before
    assert stage.is_file() and stage.stat().st_mtime_ns == marker_stamp and stage.stat().st_size == 0
