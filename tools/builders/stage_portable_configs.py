"""Stage only the public portable configs from the pinned local Git commit."""

from __future__ import annotations

import argparse
import os
import re
import stat
import subprocess
from pathlib import Path

PUBLIC_CONFIGS = (
    "component_trust.pub.pem",
    "full_pipeline.yaml",
    "logging.example.yaml",
    "metrics.example.yaml",
    "plugin_trust.pub.pem",
    "project.yaml",
    "update_trust.pub.pem",
)
_OBJECT_ID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _git(project_root: Path, *args: str) -> bytes:
    # Raw Git objects are the source of truth, not autocrlf, a replacement
    # object, the index, or a promisor remote that needs to fetch missing data.
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
    try:
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(project_root), *args],
            env=env,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError("portable configs require a complete local Git checkout at the pinned commit") from exc


def _public_blobs(project_root: Path, commit: str) -> dict[str, bytes]:
    paths = {f"configs/{name}": name for name in PUBLIC_CONFIGS}
    listing = _git(project_root, "ls-tree", "-rz", "--full-tree", commit, "--", *paths)
    blobs: dict[str, bytes] = {}
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        name = paths.get(os.fsdecode(path))
        if name is None or mode != b"100644" or kind != b"blob" or not _OBJECT_ID.fullmatch(oid):
            raise ValueError("portable configs must be explicitly allowed regular Git files (not links or gitlinks)")
        if name in blobs:
            raise ValueError("duplicate portable config entry")
        blobs[name] = _git(project_root, "cat-file", "blob", oid.decode("ascii"))
    if missing := set(PUBLIC_CONFIGS) - blobs.keys():
        raise ValueError(f"required public config is missing at pinned commit: {', '.join(sorted(missing))}")
    return blobs


def _plain_staging_root(path: Path) -> Path:
    """Reject aliases along the existing path owned by the build, without resolving them."""
    if path.anchor and not path.is_absolute():
        raise ValueError("portable configs staging requires an unambiguous path")
    absolute = path.absolute()
    if ".." in absolute.parts:
        raise ValueError("portable configs staging path must not contain '..'")
    for directory in (*reversed(absolute.parents), absolute):
        status = directory.lstat()
        if (
            not stat.S_ISDIR(status.st_mode)
            or getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError(f"portable configs staging path is not a regular directory: {directory}")
    return absolute


def stage_portable_configs(project_root: Path, release_root: Path, commit: str) -> int:
    if not commit.isascii() or not _OBJECT_ID.fullmatch(commit.encode("ascii")):
        raise ValueError("portable configs require the full pinned Git commit ID")
    project_root = project_root.resolve(strict=True)
    top = Path(os.fsdecode(_git(project_root, "rev-parse", "--show-toplevel").rstrip(b"\r\n"))).resolve()
    if project_root != top:
        raise ValueError("portable configs require the Git repository root")
    if _git(project_root, "rev-parse", "--verify", "HEAD^{commit}").strip() != commit.encode("ascii"):
        raise ValueError("Git HEAD changed after the portable build pinned its commit")
    # Validate all inputs before creating the destination. Existing entries,
    # including links (even dangling ones), must never be merged or overwritten.
    blobs = _public_blobs(project_root, commit)
    # The caller owns a fresh staging tree exclusively; check the complete
    # existing path at our write boundary, not the rest of the builder's tree.
    destination = _plain_staging_root(release_root) / "configs"
    destination.mkdir(exist_ok=False)
    for name, content in blobs.items():
        with (destination / name).open("xb") as output:
            output.write(content)
    return len(blobs)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--release-root", required=True, type=Path)
    parser.add_argument("--commit", required=True)
    args = parser.parse_args()
    try:
        count = stage_portable_configs(args.project_root, args.release_root, args.commit)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"portable configs: {exc}\n")
    print(f"portable configs: staged {count} public files from {args.commit}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
