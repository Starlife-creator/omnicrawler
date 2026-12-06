"""Detach local installations before reporting that they are gone."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path


def remove_installed_tree(root: Path, target: Path) -> Path | None:
    """Detach atomically on the same volume; report any pending cleanup."""
    installed_root = root.resolve()
    resolved = target.resolve()
    if resolved == installed_root or not resolved.is_relative_to(installed_root):
        raise ValueError("Uninstall target is outside the installed-package directory")
    if target.is_symlink() or target.is_junction() or not target.is_dir():
        raise ValueError("Uninstall target is not a regular installed directory")
    quarantine = Path(tempfile.mkdtemp(prefix=".omnicrawler-uninstalled-", dir=installed_root.parent))
    try:
        target.rename(quarantine / "package")
    except OSError:
        quarantine.rmdir()
        raise
    try:
        shutil.rmtree(quarantine)
    except OSError:
        return quarantine
    return None
