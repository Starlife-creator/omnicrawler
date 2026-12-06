"""Build a versioned source archive from a single committed Git tree."""

from __future__ import annotations

import argparse
import os
import subprocess
import tempfile
import tomllib
import zipfile
from pathlib import Path


def _git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf", "-C", str(root), *args])


def build_source_archive(root: Path, output_dir: Path, revision: str = "HEAD") -> Path:
    root = root.resolve()
    top = Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").strip())).resolve()
    if root != top:
        raise ValueError("source archive requires the Git repository root")
    commit = _git(root, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").decode("ascii").strip()
    metadata = tomllib.loads(_git(root, "show", f"{commit}:pyproject.toml").decode("utf-8"))
    version = str(metadata["project"]["version"])
    name = f"OmniCrawler-{version}-Source"
    if Path(name).name != name or any(char in name for char in ('/', chr(92), ':')):
        raise ValueError("invalid package version for source archive filename")

    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / f"{name}.zip"
    with tempfile.TemporaryDirectory(prefix=".source-archive-", dir=output_dir) as temp:
        staged = Path(temp) / "archive.zip"
        _git(root, "archive", "--format=zip", f"--prefix={name}/", f"--output={staged}", commit)
        with zipfile.ZipFile(staged) as archive:
            archive.getinfo(f"{name}/pyproject.toml")
        os.replace(staged, output)
    return output


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("project_root", nargs="?", type=Path, default=Path.cwd())
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    parser.add_argument("--revision", default="HEAD", help="Git commit, tag or branch (default: HEAD)")
    args = parser.parse_args()
    print(build_source_archive(args.project_root, args.output_dir, args.revision))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
