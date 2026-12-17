from __future__ import annotations

import shutil
import stat
import time
from os import scandir
from pathlib import Path

from ..core.config import AppConfig
from ..core.utils import human_bytes


class ResourceLimitError(RuntimeError):
    """Raised when continuing a run could exhaust a local machine resource."""


class ResourceGuard:
    def __init__(self, config: AppConfig) -> None:
        settings = config.section("resources")
        self.workspace = config.workspace.resolve()
        self.minimum_free_disk_bytes = max(0, int(settings.get("minimum_free_disk_bytes", 0)))
        self.maximum_runtime_seconds = max(0.0, float(settings.get("maximum_runtime_seconds", 0)))
        self.maximum_workspace_bytes = max(0, int(settings.get("maximum_workspace_bytes", 0)))
        self.check_interval_seconds = max(0.0, float(settings.get("check_interval_seconds", 5)))
        self.started = time.monotonic()
        self._last_check = 0.0

    def check(self, *, force: bool = False) -> dict[str, int | float]:
        now = time.monotonic()
        elapsed = now - self.started
        if self.maximum_runtime_seconds and elapsed >= self.maximum_runtime_seconds:
            raise ResourceLimitError(
                f"Maximum runtime reached ({self.maximum_runtime_seconds:g} seconds)"
            )
        if not force and now - self._last_check < self.check_interval_seconds:
            return {"elapsed_seconds": elapsed}
        self._last_check = now

        usage = shutil.disk_usage(self.workspace)
        if self.minimum_free_disk_bytes and usage.free < self.minimum_free_disk_bytes:
            raise ResourceLimitError(
                f"Free disk space {human_bytes(usage.free)} is below safety reserve "
                f"{human_bytes(self.minimum_free_disk_bytes)}"
            )
        workspace_bytes = self.check_workspace_bytes() if self.maximum_workspace_bytes else 0
        return {
            "elapsed_seconds": elapsed,
            "disk_free_bytes": usage.free,
            "workspace_bytes": workspace_bytes,
        }

    def check_workspace_bytes(self, copy_bytes: int = 0, copy_directory: Path | None = None) -> int:
        """Measure live logical bytes, including a pending owned rollback copy if supplied."""
        if not self.maximum_workspace_bytes:
            return 0
        if copy_bytes < 0 or (copy_bytes and copy_directory is None):
            raise ValueError("Rollback copy admission requires a size and destination directory")
        remaining = self.maximum_workspace_bytes - copy_bytes
        if remaining <= 0:
            raise ResourceLimitError("Rollback copy would reach the configured workspace size limit")
        workspace_bytes = _directory_size(self.workspace, stop_at=remaining)
        if workspace_bytes >= remaining:
            if copy_bytes:
                raise ResourceLimitError("Rollback copy would reach the configured workspace size limit")
            raise ResourceLimitError(
                f"Workspace size at least {workspace_bytes} bytes reached limit {self.maximum_workspace_bytes} bytes"
            )
        if copy_bytes and copy_directory is not None and self.minimum_free_disk_bytes:
            # This is a fresh headroom check, not an OS reservation.
            try:
                free = shutil.disk_usage(copy_directory).free
            except OSError:
                raise ResourceLimitError("Unable to check free disk space for rollback copy") from None
            if free - copy_bytes < self.minimum_free_disk_bytes:
                raise ResourceLimitError("Rollback copy would consume the configured free disk reserve")
        return workspace_bytes


def _directory_size(root: Path, *, stop_at: int = 0) -> int:
    """Sample logical bytes in one walk, or a lower bound once the limit is met.

    A directory timestamp and entry count both miss growth of open files such
    as the SQLite WAL. Do not keep file or root snapshots across samples.
    """
    total = 0

    def visit(directory: str) -> None:
        nonlocal total
        with scandir(directory) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        total += info.st_size
                    elif stat.S_ISDIR(info.st_mode) and not entry.is_junction():
                        visit(entry.path)
                except FileNotFoundError:
                    continue  # e.g. a temporary file removed since enumeration
                if stop_at and total >= stop_at:
                    return

    try:
        if root.is_symlink() or root.is_junction():
            raise ResourceLimitError("Workspace size cannot be measured through a link")
        visit(str(root))
    except (OSError, RecursionError):
        raise ResourceLimitError("Unable to measure workspace size safely") from None
    return total
