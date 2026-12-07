"""Read-only filesystem checks for a configured workspace that may not exist yet."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

DISK_SPACE_UNKNOWN = "无法核实工作区所在磁盘的可用空间；请在运行前手动核对。"


@dataclass(frozen=True, slots=True)
class WorkspaceStorage:
    directory: Path | None  # Existing directory whose filesystem would hold the workspace
    write_error: str | None
    free_bytes: int | None


def inspect_workspace_storage(workspace: Path) -> WorkspaceStorage:
    """Check the target itself or its nearest existing ancestor, never the config disk."""
    inaccessible = "无法访问 project.workspace 路径；请检查磁盘是否挂载及当前用户的目录权限。"
    for path in (workspace, *workspace.parents):
        try:
            # lstat finds occupied entries, including dangling links. ENOTDIR further
            # down the path means an ancestor is a file; walk back to that entry.
            try:
                path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if not path.is_dir():
                obstruction = (
                    "project.workspace 或其上级不是有效目录；请将工作区改为可写目录，"
                    "不要指向普通文件或失效的目录链接。"
                )
                return WorkspaceStorage(None, obstruction, None)
            writable = os.access(path, os.W_OK | os.X_OK)
        except OSError:
            return WorkspaceStorage(None, inaccessible, None)

        try:
            free = shutil.disk_usage(path).free
        except OSError:
            free = None
        error = None if writable else "project.workspace 所在目录不允许当前用户写入或进入；请改用可写目录或检查权限。"
        return WorkspaceStorage(path, error, free)

    return WorkspaceStorage(None, inaccessible, None)
