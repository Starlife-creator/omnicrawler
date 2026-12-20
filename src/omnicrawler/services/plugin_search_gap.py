"""Prove a plugin search gap only for the loader's configured default roots."""

from __future__ import annotations

import os
import stat
from typing import Any

DEFAULT_PLUGIN_SEARCH_PATHS = frozenset({"plugins/", "plugins_installed/"})


def plugin_search_gap(config: Any) -> str:
    """Only prove a gap in the actual loader's configured roots, never system-wide absence."""
    paths = config.section("plugins").get("paths", [])
    if not isinstance(paths, list):
        return ""
    if not paths:
        return "plugins.paths 为空，正式任务未选择插件加载路径。"
    if config.root.drive.startswith("\\\\"):
        return ""
    for entry in paths:
        if not isinstance(entry, str) or entry not in DEFAULT_PLUGIN_SEARCH_PATHS:
            return ""
        # Do not follow links, inspect files or recursively scan for possible providers.
        path = config.root / entry
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return ""
        if (not stat.S_ISDIR(metadata.st_mode)
                or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return ""
        try:
            with os.scandir(path) as children:
                if next(children, None) is not None:
                    return ""
        except OSError:
            return ""
    return "本任务配置的默认插件目录均为空或不存在。"
