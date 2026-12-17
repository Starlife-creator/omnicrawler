"""Materialize only the event's committed Git source for official portable CI."""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import json
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# Git is a standard subprocess here, not a CI build step or an SSH client.
# Preserve only the executable search path and OS/runtime basics.
_GIT_OS_ENV = (
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE",
    "TEMP", "TMP", "TMPDIR", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES",
)


def _git_env(control: Path, inherited: Mapping[str, str] | None = None) -> dict[str, str]:
    # Never enumerate/copy the parent environment: the Git child has no use
    # for CI authorization, provider credentials, SSH agents or user's home.
    parent = os.environ if inherited is None else inherited
    env = {name: value for name in _GIT_OS_ENV if (value := parent.get(name)) is not None}
    env.update(
        HOME=str(control),
        USERPROFILE=str(control),
        APPDATA=str(control),
        LOCALAPPDATA=str(control),
        XDG_CONFIG_HOME=str(control),
        GIT_CONFIG_GLOBAL=str(control / "empty-config"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ATTR_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
    )
    return env


def _git(control: Path, cwd: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--no-replace-objects",
         "-c", "protocol.allow=never", "-c", "core.fsmonitor=false", "-c", "core.autocrlf=false",
         "-c", f"core.hooksPath={control / 'empty-dir'}",
         "-c", f"core.attributesFile={control / 'empty-config'}",
         "-C", str(cwd), *args],
        env=_git_env(control),
    )


def _path(value: bytes) -> Path:
    return Path(os.fsdecode(value.rstrip(b"\r\n"))).resolve(strict=True)


def materialize(project_root: Path, revision: str, scratch: Path) -> tuple[Path, str]:
    if not _OID.fullmatch(revision):
        raise ValueError("release revision must be an exact Git object ID")
    project_root = project_root.resolve(strict=True)
    scratch = scratch.absolute()
    scratch = scratch.parent.resolve(strict=True) / scratch.name
    if scratch.is_relative_to(project_root):
        raise ValueError("release CI scratch must be outside the source checkout")
    # The runner owns this directory for the job. Never replace or clean an
    # existing directory, nor leave anything in the original checkout.
    scratch.mkdir(mode=0o700)
    control = scratch / "git-control"
    control.mkdir()
    empty = control / "empty-dir"
    empty.mkdir()
    (control / "empty-config").touch()
    if _path(_git(control, project_root, "rev-parse", "--show-toplevel")) != project_root:
        raise ValueError("release CI requires the original repository root")
    pin = _git(control, project_root, "rev-parse", "--verify", f"{revision}^{{commit}}").decode("ascii").strip()
    head = _git(control, project_root, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    if not _OID.fullmatch(pin) or pin != head:
        raise ValueError("release Git checkout does not match the event commit")
    # A formal checkout must never bring in an external target. The committed
    # source tree currently consists of regular files. Refuse links/gitlinks
    # instead of dropping their content or following it unexpectedly.
    for entry in _git(control, project_root, "ls-tree", "-rz", "--full-tree", pin).split(b"\0"):
        if entry and entry.split(b" ", 1)[0] not in (b"100644", b"100755"):
            raise ValueError("release source pin includes a non-regular Git entry")

    objects = _path(_git(control, project_root, "rev-parse", "--path-format=absolute", "--git-path", "objects"))
    objects_path = objects.as_posix()
    if "\r" in objects_path or "\n" in objects_path or not objects.is_dir():
        raise ValueError("invalid source Git object directory")
    fmt = _git(control, project_root, "rev-parse", "--show-object-format").decode("ascii").strip()
    if fmt not in {"sha1", "sha256"}:
        raise ValueError("unsupported source Git object format")

    tree = scratch / "checkout"
    tree.mkdir()
    _git(control, tree, "init", "--quiet", f"--template={empty}", f"--object-format={fmt}")
    # This is not a clone/fetch: the new repository uses a read-only alternate
    # object path from this job's existing checkout. No remotes are configured.
    alternates = tree / ".git" / "objects" / "info" / "alternates"
    alternates.write_bytes(os.fsencode(objects_path) + b"\n")
    _git(control, tree, "switch", "--quiet", "--detach", "--no-recurse-submodules", pin)
    actual = _git(control, tree, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    if actual != pin or _git(control, tree, "status", "--porcelain", "--untracked-files=all"):
        raise RuntimeError("private release checkout is not the exact clean pin")
    return tree, pin


def verify_python_source(tree: Path) -> None:
    """Before attestation, confirm the *builder's* environment used private source."""
    tree = tree.resolve(strict=True)
    expected = (tree / "src/omnicrawler/__init__.py").resolve(strict=True)
    spec = importlib.util.find_spec("omnicrawler")
    if spec is None or spec.origin is None or Path(spec.origin).resolve() != expected:
        raise RuntimeError("builder Python does not resolve OmniCrawler from the pinned private source")
    raw = importlib.metadata.distribution("omnicrawler-platform").read_text("direct_url.json")
    metadata = json.loads(raw) if raw is not None else {}
    url = urlsplit(metadata.get("url", ""))
    if (
        url.scheme != "file" or url.netloc or url.query or url.fragment
        or metadata.get("dir_info", {}).get("editable") is not True
        or Path(url2pathname(url.path)).resolve() != tree
    ):
        raise RuntimeError("builder editable metadata does not refer to the pinned private source")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("checkout")
    create.add_argument("--project-root", type=Path, required=True)
    create.add_argument("--revision", required=True)
    create.add_argument("--scratch", type=Path, required=True)
    verify = commands.add_parser("verify-python")
    verify.add_argument("--source-root", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "checkout":
        _, pin = materialize(args.project_root, args.revision, args.scratch)
        print(f"Private portable build source: {pin}")
    else:
        verify_python_source(args.source_root)
        print("Builder editable source: verified private checkout")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
