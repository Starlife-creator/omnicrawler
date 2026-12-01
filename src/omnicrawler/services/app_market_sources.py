"""应用级市场索引源（**不绑定到某个任务**）。

## 为什么需要这个模块（2026-12-01 用户实测反馈）

市场索引源此前只能写进**项目配置**（``plugins.catalogs``）。由此产生三个问题：

1. 用户点「管理源…」时，若还没保存过项目，只会弹一句「项目配置尚未保存，
   先保存配置后再管理索引源」——**窗口根本打不开**，而用户想做的是
   「换个市场源」，这跟「某个任务抓什么」毫无关系；
2. 换一个项目就要重配一遍源；
3. 市场面板本身的可见性也被项目存在与否绑架。

市场索引源是**应用级配置**：它决定「去哪些仓库找插件」，与任务的站点/字段/
产物无关。本模块把它落到应用数据根下的独立文件：

.. code-block:: text

   <portable_data_root>/.omnicrawler/market-sources.yaml

## 与项目配置的关系（向后兼容，绝不丢用户已配的源）

* 读取：**应用级源 + 项目级源**合并；同 URL 以应用级为准（用户最近一次在
  应用级界面上的显式选择优先）；
* 写入：只写应用级文件；项目配置**不动**（不替用户改项目，避免「换个源
  把任务配置也改了」）；
* 项目配置里已有的 ``plugins.catalogs`` 继续生效——老用户升级后不会突然少源。

## 失败模式

文件损坏（不是映射 / catalogs 不是列表）⇒ **读到空表并显式告警**，不抛异常：
源管理界面必须永远能打开，否则用户连「把它改回来」的入口都没有。
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any

import yaml

LOGGER = logging.getLogger(__name__)

#: 应用级市场源文件名（位于应用数据根的 ``.omnicrawler/`` 下）。
APP_SOURCES_NAME = "market-sources.yaml"
#: 合法的 kind 取值（与 config.plugin_catalogs 同一口径）。
VALID_KINDS = ("curated", "community", "topic")


def app_sources_path() -> Path:
    """应用级市场源文件的路径（不保证存在）。"""
    from ..core.runtime_paths import portable_data_root

    return portable_data_root() / ".omnicrawler" / APP_SOURCES_NAME


def _normalize(raw: Any) -> list[dict[str, Any]]:
    """把任意结构收敛成合法源列表；坏条目**跳过**，不整体失败。"""
    if not isinstance(raw, dict):
        return []
    items = raw.get("catalogs")
    if not isinstance(items, list):
        return []
    sources: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        kind = str(item.get("kind") or "community").strip() or "community"
        if kind not in VALID_KINDS:
            kind = "community"
        try:
            priority = int(item.get("priority", 100))
        except (TypeError, ValueError):
            priority = 100
        sources.append(
            {
                "url": url,
                "trust": str(item.get("trust") or "").strip(),
                "kind": kind,
                "priority": priority,
                "enabled": bool(item.get("enabled", True)),
                "index": index,
            }
        )
    return sources


def load_app_sources() -> list[dict[str, Any]]:
    """读应用级源。文件缺失 / 损坏 ⇒ 空表（并告警），**不抛异常**。"""
    path = app_sources_path()
    if not path.is_file():
        return []
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        LOGGER.warning("应用级市场源读取失败（按空表处理）: %s: %s", path, exc)
        return []
    sources = _normalize(raw)
    if not sources and raw:
        LOGGER.warning("应用级市场源结构异常（按空表处理）: %s", path)
    return sources


def save_app_sources(sources: list[dict[str, Any]]) -> None:
    """写应用级源（原子写：先写临时文件再替换，避免半个文件）。"""
    path = app_sources_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "catalogs": [
            {
                "url": s["url"],
                "kind": s["kind"],
                "priority": int(s["priority"]),
                "enabled": bool(s["enabled"]),
                **({"trust": s["trust"]} if s.get("trust") else {}),
            }
            for s in sources
        ]
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    tmp.replace(path)


def merge_sources(
    app_sources: list[dict[str, Any]], project_sources: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """应用级 + 项目级合并；同 URL 以**应用级**为准。

    顺序：应用级在前（用户显式选择优先），项目级独有的随后（兼容老配置）。
    """
    seen: set[str] = set()
    merged: list[dict[str, Any]] = []
    for source in list(app_sources) + list(project_sources):
        url = str(source.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        merged.append(copy.deepcopy(dict(source)))
    return merged
