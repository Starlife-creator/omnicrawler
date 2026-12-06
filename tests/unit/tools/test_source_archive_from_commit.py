from __future__ import annotations

import shutil
import subprocess
import zipfile

import pytest

from tools.builders.build_source_archive import build_source_archive


@pytest.mark.skipif(shutil.which("git") is None, reason="requires Git")
def test_source_archive_uses_only_the_chosen_commit(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    def write(name, text):
        (root / name).write_text(text, encoding="utf-8")

    git("init", "-q")
    write(".gitignore", ".env\noutput/\n")
    write("pyproject.toml", '[project]\nname = "demo"\nversion = "1.2.3"\n')
    write("source.py", "COMMITTED = True\n")
    git("add", ".gitignore", "pyproject.toml", "source.py")
    git("-c", "user.name=Archive Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")

    write(".env", "LOCAL_FIXTURE_TOKEN=not-a-secret\n")
    (root / "output").mkdir()
    write("output/local.txt", "not a release input\n")
    write("pyproject.toml", '[project]\nname = "demo"\nversion = "9.9.9"\n')
    write("source.py", "COMMITTED = False\n")
    archive = build_source_archive(root, tmp_path / "dist")
    assert archive.name == "OmniCrawler-1.2.3-Source.zip"
    with zipfile.ZipFile(archive) as bundle:
        assert not any(name.endswith("/.env") or "/output/" in name for name in bundle.namelist())
        committed = subprocess.check_output(["git", "-C", str(root), "show", "HEAD:source.py"])
        assert bundle.read("OmniCrawler-1.2.3-Source/source.py") == committed
        assert b"COMMITTED = True" in committed
