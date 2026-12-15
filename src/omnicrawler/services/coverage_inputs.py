"""Bounded, literal inputs for the offline coverage model. Never load a task or resolve its references."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

import yaml

from ..core.errors import ConfigParseError

_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_PATH = re.compile(r"(?:/[A-Za-z0-9_~-][A-Za-z0-9_.~-]*)+")
_KEY = re.compile(r"[a-zA-Z_][a-zA-Z_0-9]{0,63}")


def _check(ok: bool) -> None:
    if not ok:
        raise ValueError


def _read(name: str, limit: int) -> str:
    # Reject network/device names before any path inspection or resolution.
    win = PureWindowsPath(name)
    _check(bool(name.strip()) and not name.startswith(("//", "\\")) and ".." not in win.parts)
    _check(not win.drive or (sys.platform == "win32" and win.is_absolute() and len(win.drive) == 2))
    path = Path(name).absolute()
    if sys.platform == "win32":
        import ctypes

        _check(len(path.drive) == 2 and ctypes.windll.kernel32.GetDriveTypeW(path.anchor) in (2, 3, 6))
        reserved = getattr(os.path, "isreserved", None)
        for part in path.parts[1:]:
            _check(":" not in part and part == part.rstrip(" ."))
            _check(not (reserved(part) if reserved else PureWindowsPath(part).is_reserved()))
    for item in (*reversed(path.parents), path):
        meta = item.lstat()
        _check(not stat.S_ISLNK(meta.st_mode)
               and not getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    _check(stat.S_ISREG(meta.st_mode) and 0 < meta.st_size <= limit)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        _check(os.path.samestat(meta, os.fstat(stream.fileno())))
        data = stream.read(limit + 1)
    _check(len(data) == meta.st_size)
    return data.decode("utf-8")


class _LiteralTask(yaml.SafeLoader):
    """Reject tags, anchors/aliases and deep input *before* construction."""

    depth = 0
    nodes = 0

    def compose_node(self, parent: yaml.Node | None, index: object) -> yaml.Node:
        event = self.peek_event()
        self.nodes += 1
        self.depth += 1
        _check(self.depth <= 8 and self.nodes <= 512 and not getattr(event, "anchor", None)
               and not getattr(event, "tag", None))
        node = super().compose_node(parent, index)
        self.depth -= 1
        return node

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[str, Any]:
        keys = [key.value for key, _ in node.value if key.tag == "tag:yaml.org,2002:str"]
        _check(len(keys) == len(set(keys)) == len(node.value))
        return super().construct_mapping(node, deep=deep)


def _literal(value: Any, depth: int = 0) -> None:
    _check(depth <= 8)
    if isinstance(value, dict):
        for key, child in value.items():
            _literal(key, depth + 1)
            _literal(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _literal(child, depth + 1)
    elif isinstance(value, str):
        _check(0 < len(value) <= 2048 and value.isprintable() and value == value.strip()
               and "$" not in value and "secret://" not in value.casefold())
    else:
        _check(type(value) in (bool, int))


def _keys(obj: Any, required: str, optional: str = "") -> None:
    need = set(required.split())
    _check(isinstance(obj, dict) and need <= obj.keys() <= need.union(optional.split()))


def _integer(value: Any, low: int, high: int) -> None:
    _check(type(value) is int and low <= value <= high)


def _task(raw: Any) -> tuple[list[str], str, int]:
    _literal(raw)
    _keys(raw, "source crawl http egress plugins incremental extract", "config_version project")
    _check(raw.get("config_version", 5) == 5)
    _keys(raw.get("project", {}), "", "name workspace")
    _check(all(isinstance(v, str) for v in raw.get("project", {}).values()))
    crawl, source, http, egress = raw["crawl"], raw["source"], raw["http"], raw["egress"]
    _keys(crawl, "strategy max_depth max_requests max_pages", "same_host")
    _check(crawl["strategy"] == "priority" and crawl.get("same_host", True) is True)
    _integer(crawl["max_depth"], 0, 0)
    _integer(crawl["max_pages"], 1, 1_000_000)  # Same upper bound as ordinary task validation.
    _integer(crawl["max_requests"], 1, 100_000_000)
    _keys(source, "kind seeds", "method")
    _check(source["kind"] == "crawl" and source.get("method", "GET") == "GET")
    _keys(egress, "allowed_domains", "enabled allowed_schemes allowed_ports")
    _check(egress.get("enabled", True) is True and egress.get("allowed_schemes", ["https"]) == ["https"]
           and egress.get("allowed_ports", [443]) == [443])
    domains, seeds = egress["allowed_domains"], source["seeds"]
    _check(isinstance(domains, list) and len(domains) == 1)
    host = domains[0]
    _check(isinstance(host, str) and len(host) <= 253 and _DOMAIN.fullmatch(host) is not None
           and not host.endswith((".local", ".localhost", ".internal")))
    _check(isinstance(seeds, list) and 2 <= len(seeds) <= 96 and len(set(seeds)) == len(seeds))
    prefix = "https://" + host
    _check(all(isinstance(url, str) and url.startswith(prefix)
               and _PATH.fullmatch(url[len(prefix):]) is not None for url in seeds))
    secure = "verify_tls respect_robots robots_fail_closed resolve_dns dns_fail_closed"
    _keys(http, "retries max_redirects auto_browser_fallback", secure + " engine")
    _check(http.get("engine", "urllib") == "urllib" and http["auto_browser_fallback"] is False
           and all(http.get(flag, True) is True for flag in secure.split()))
    _integer(http["retries"], 0, 0)
    _integer(http["max_redirects"], 0, 0)
    _check(raw["plugins"] == {"paths": [], "enabled_market_plugins": []})
    _keys(raw["incremental"], "skip_unchanged")
    _check(raw["incremental"]["skip_unchanged"] is False)
    extract = raw["extract"]
    _keys(extract, "mode fields deduplicate_by item_selector")
    fields = extract["fields"]
    _check(extract["mode"] == "html" and isinstance(fields, dict) and len(fields) == 1)
    field = next(iter(fields))
    _check(_KEY.fullmatch(field) is not None and extract["deduplicate_by"] == [field])
    _keys(fields[field], "selector required")
    _check(fields[field]["required"] is True and isinstance(fields[field]["selector"], str)
           and isinstance(extract["item_selector"], str))
    return seeds, field, min(len(seeds), crawl["max_requests"], crawl["max_pages"])


@dataclass(frozen=True)
class CoverageModel:
    budget: int
    candidates: list[int]  # member bitsets in task order
    weights: list[int]
    groups: list[tuple[int, int]]  # member bitset and floor in declaration order
    unit_cost: bool


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    _check(len(obj) == len(pairs))
    return obj


def _manifest(raw: Any, seeds: list[str], field: str, budget: int) -> CoverageModel:
    _literal(raw)
    _keys(raw, "version snapshot field units candidates weights floors", "roster")
    _integer(raw["version"], 1, 1)
    _check(raw["field"] == field and raw["units"] == "coordinator_submission"
           and isinstance(raw["snapshot"], str) and len(raw["snapshot"]) <= 128)
    weights, floors, roster = raw["weights"], raw["floors"], raw.get("roster", {})
    _check(isinstance(weights, dict) and 1 <= len(weights) <= 1024)
    for member, weight in weights.items():
        _check(len(member) <= 128)
        _integer(weight, 0, 100_000)
    bits = {member: 1 << i for i, member in enumerate(weights)}

    def membership(ids: Any, limit: int) -> int:
        _check(isinstance(ids, list) and 1 <= len(ids) <= limit and len(ids) == len(set(ids)))
        return sum(bits[member] for member in ids)

    rows = raw["candidates"]
    _check(isinstance(rows, list) and len(rows) == len(seeds))
    masks: dict[str, int] = {}
    unit_cost = True
    for row in rows:
        _keys(row, "seed members cost")
        _check(row["seed"] in seeds and row["seed"] not in masks)
        _integer(row["cost"], 1, 100_000)
        unit_cost &= row["cost"] == 1
        masks[row["seed"]] = membership(row["members"], 64)

    _check(isinstance(roster, dict) and isinstance(floors, dict) and 1 <= len(floors) <= 8)
    _check(not roster or floors.keys() == roster.keys())
    groups = []
    seen = 0
    # Group numbers are defined by roster declaration order, not by the floor map.
    for group in roster or floors:
        floor = floors[group]
        _check(len(group) <= 128)
        _integer(floor, 0, len(weights))
        if roster:
            mask = membership(roster[group], len(weights))
            _check(not seen & mask and floor <= mask.bit_count())
            groups.append((mask, floor))
            seen |= mask
    _check(not roster or seen.bit_count() == len(weights))
    return CoverageModel(budget, [masks[url] for url in seeds], list(weights.values()), groups, unit_cost)


def read_coverage_inputs(config: str, manifest: str) -> CoverageModel:
    # No load_config, environment expansion, plugins or workspace lookup. Do not expose
    # parser exception chains: even a malformed key, filename or YAML excerpt may be private.
    try:
        task = _task(yaml.load(_read(config, 1 << 20), Loader=_LiteralTask))
    except (OSError, ValueError, TypeError, RecursionError, OverflowError, yaml.YAMLError):
        raise ConfigParseError("覆盖预估仅支持本地小型静态任务，请核对配置与允许的任务范围") from None
    try:
        raw = json.loads(_read(manifest, 128 << 10), object_pairs_hook=_unique)
        return _manifest(raw, *task)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
        error = ConfigParseError("覆盖清单无效，请核对本地文件、版本、种子映射、成员、权重和组下限")
        error.suggestion = "请提供静态种子的已知成员清单 JSON；普通覆盖预估不支持依赖图。"
        raise error from None
