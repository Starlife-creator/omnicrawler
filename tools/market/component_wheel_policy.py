"""Offline wheel declaration policy; never install or execute a component.

Callers retain their existing recipe authority, platform envelope, manifests,
and local scan policy. The cell rule consumes the caller's existing geometry.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import NamedTuple
from urllib.parse import unquote, urlsplit


def _recipe_digest(recipe: dict) -> str:
    """配方稳定摘要（规范化序列化后 sha256），与主仓同算法。"""
    import hashlib

    canonical = json.dumps(
        recipe, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(canonical).hexdigest()


def component_kind(recipe: dict) -> str:
    """取组件种类（缺省 wheel-pack）。"""
    value = str(recipe.get("kind") or "wheel-pack").strip().lower()
    return value or "wheel-pack"


def normalize_distribution(name: str) -> str:
    """PEP 503 distribution name, not the Python import or artifact name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def required_distributions(recipe: dict) -> set[str]:
    """Read only the host's direct required declarations; this is not an extras resolver."""
    value = recipe.get("requires")
    if value is None:
        return set()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, dict)) or not value or (
        isinstance(value, dict) and not all(isinstance(c, str) for c in value.values())
    ):
        raise ValueError("requires 必须是非空的包名列表或包名到版本约束字符串的映射")
    if not all(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name.strip())
               for name in value):
        raise ValueError("requires 含非法发行包名")
    normalized = {normalize_distribution(name.strip()) for name in value}
    if len(normalized) != len(value):
        raise ValueError("requires 含重复发行包名")
    return normalized


# Exact wheel name/version fields; no network, install or dependency resolution.
_WHEEL_BASENAME = re.compile(
    r"([a-z0-9](?:[a-z0-9._]*[a-z0-9])?)-(?P<version>v?[0-9][a-z0-9.!+_]*)-"
    r"(?:[0-9][^/\\-]*-)?[a-z0-9_.]+-[a-z0-9_.]+-[a-z0-9_.]+\.whl",
    re.IGNORECASE | re.ASCII,
)


def check_wheel_lock(recipe: dict, lock_path: Path) -> tuple[int, list[str]]:
    """Shared read-only result for the recipe gate and the author's --check command."""
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return 0, [f"{lock_path.name} 无法读取：{exc}"]
    if not isinstance(lock, dict):
        return 0, [f"{lock_path.name} 必须是 JSON 对象"]
    problems = []
    if lock.get("recipe_digest") != _recipe_digest(recipe):
        problems.append(f"{lock_path.name} 已过期（配方的 recipe_digest 与快照不符）")
    packages = lock.get("packages")
    if not isinstance(packages, list) or not packages or not all(
        isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", name)
        for name in packages
    ):
        return 0, [*problems, f"{lock_path.name} 的 packages 必须是非空的发行包名称列表"]
    expected = {normalize_distribution(name) for name in packages}
    available = set()
    for artifact in recipe["artifacts"]:
        if artifact.get("format") not in (None, "whl"):
            continue
        try:
            path = urlsplit(str(artifact.get("url") or "")).path
        except ValueError:
            continue  # An invalid URL is no evidence for a distribution.
        match = _WHEEL_BASENAME.fullmatch(unquote(path.rsplit("/", 1)[-1]))
        if match:
            available.add(normalize_distribution(match[1]))
    missing = sorted(expected - available)
    if missing:
        problems.append(f"配方缺少闭包声明的包 {missing}（按 wheel 文件名中的完整发行包名核对）")
    return len(expected), problems


def _supports_cpython_wheel_abi(filename: str, target: str) -> bool:
    # Same narrow tag semantics as host component_recipe._supports_wheel_abi.
    # No newer CPython or ABI3 build can prove support for an earlier interpreter.
    if not re.fullmatch(r"cp\d{2,}", target):
        return True
    parts = filename[:-4].rsplit("-", 3)
    if len(parts) != 4 or filename == "langdetect-1.0.9-py2-none-any.whl":
        return True  # The host explicitly accepts this known shipped backport.
    _, python_tags, wheel_abis, _ = parts
    native_tags = {target, f"py{target[2]}", f"py{target[2:]}"}
    compatible_abis = set(wheel_abis.split(".")) & {target, "abi3", "none"}
    for tag in python_tags.split("."):
        if tag in native_tags and compatible_abis:
            return True
        if (
            wheel_abis == "abi3" and re.fullmatch(r"cp\d{2,}", tag)
            and tag[2] == target[2] and int(tag[3:]) <= int(target[3:])
        ):
            return True
    return False


def _global_python_abis(recipe: dict) -> list[str] | None:
    # The host supports both a legacy singleton and the current list.
    value = recipe.get("python_abi") or []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(tag, str) and tag for tag in value):
        return value
    return None


def _host_wheel_arch_allows(url: str, target: str) -> bool:
    # component_recipe.artifacts_for_platform checks these tokens on the
    # whole final URL segment in this order. This can only veto a real tag.
    filename = url.rsplit("/", 1)[-1].lower()
    for architecture, tokens in (
        ("aarch64", ("aarch64", "arm64")),
        ("x86_64", ("x86_64", "amd64", "win64", "x64")),
        ("universal2", ("universal2",)),
    ):
        if any(token in filename for token in tokens):
            return architecture in (target, "universal2")
    return True


def _direct_wheel_matches_cell(
    name: str, url: str, platform: str, arch: str,
    *, _norm_arch: Callable[[str], str],
) -> bool:
    """An exact, unambiguous trailing tag qualifies a direct pin, not a hint."""
    target = _norm_arch(arch)
    compatible_targets = {
        "windows": {"x86", "x86_64", "aarch64"},
        "linux": {"x86_64", "aarch64"},
        "macos": {"x86_64", "aarch64", "universal2"},
    }
    if (target not in compatible_targets.get(platform, ())
            or not _host_wheel_arch_allows(url, target)):
        return False
    suffix_parts = name[:-4].rsplit("-", 3)
    if len(suffix_parts) != 4:
        return False
    _, python_tags, wheel_abi, platform_field = suffix_parts
    if not all(re.fullmatch(r"(?:py|cp)[23][0-9]*", tag) for tag in python_tags.split(".")):
        return False
    tags = platform_field.split(".")
    if "any" in tags:
        return tags == ["any"] and wheel_abi == "none"
    # The host classifies the whole platform field by its first family
    # and detects only one architecture. Do not treat ambiguous alternatives
    # as evidence, even if a later tag happens to name the target platform.
    if platform == "windows":
        expected = {"x86": "win32", "x86_64": "win_amd64", "aarch64": "win_arm64"}[target]
        return all(tag == expected for tag in tags)
    if platform == "linux":
        return all(re.fullmatch(
            rf"(?:linux|manylinux(?:1|2010|2014|_[0-9]+_[0-9]+)|musllinux_[0-9]+_[0-9]+)_{target}", tag,
        ) for tag in tags)
    macos_tag = r"macosx_[0-9]+_[0-9]+_"
    if len(tags) == 1 and re.fullmatch(macos_tag + "universal2", tags[0]):
        return True
    suffix = {"x86_64": "x86_64", "aarch64": "arm64"}.get(target)
    return suffix is not None and all(re.fullmatch(macos_tag + suffix, tag) for tag in tags)


class _DirectWheelPin(NamedTuple):
    filename: str
    version: str
    digest: str
    destination: object
    whole_archive: bool


def _plain_release(version: str) -> tuple[str, ...] | None:
    """Only decimal releases can establish a difference here; not full PEP 440."""
    match = re.fullmatch(r"v?([0-9]+(?:[.][0-9]+)*)", version, re.IGNORECASE | re.ASCII)
    if not match:
        return None
    parts = [part.lstrip("0") or "0" for part in match[1].split(".")]
    while len(parts) > 1 and parts[-1] == "0":
        parts.pop()
    return tuple(parts)


def _mixed_direct_releases(pins: list[_DirectWheelPin], platform: str) -> list[tuple[str, str]]:
    path_type = PureWindowsPath if platform == "windows" else PurePosixPath
    by_destination: dict[PurePath, set[tuple[tuple[str, ...], str]]] = {}
    for pin in pins:
        if not pin.whole_archive:
            continue  # A projected wheel can contribute only disjoint members.
        release = _plain_release(pin.version)
        if release is None or (pin.destination is not None and not isinstance(pin.destination, str)):
            continue
        target = path_type(pin.destination or "")
        if target.anchor or ".." in target.parts:
            continue  # This does not validate or authorize a target path.
        by_destination.setdefault(target, set()).add((release, pin.digest))
    conflicts = []
    for target, fingerprints in by_destination.items():
        releases = {version for version, _ in fingerprints}
        hashes = {digest for _, digest in fingerprints}
        # Same-version platform fallbacks and identical bytes remain valid.
        if len(releases) > 1 and len(hashes) > 1:
            versions = ", ".join(sorted(".".join(version) for version in releases))
            conflicts.append((target.as_posix(), versions))
    return sorted(conflicts)


def declared_wheel_cells(
    recipe: dict,
    *,
    _norm_arch: Callable[[str], str],
    _arch_from_filename: Callable[[str], set[str]],
    _PLATFORM_TOKENS: Mapping[str, tuple[str, ...]],
) -> list[str]:
    """Check each applicable distribution for every declared platform/architecture/ABI.

    A platform/architecture union cannot prove assembly for all advertised interpreters.
    Explicit wheel-pack dependencies must appear in each applicable cell, independently
    of the advisory lock. Two unlike decimal releases with different pinned bytes
    cannot be extracted whole for the same direct role into one target in one
    declared ABI cell. Filtered or stripped member sets are not overlap evidence.
    This does not resolve bounds, suffix/epoch versions, markers or transitive deps,
    and is not a native installation or runtime smoke.
    """
    errors = []
    direct: set[str] = set()
    if component_kind(recipe) == "wheel-pack":
        declarations = recipe.get("requires")
        if isinstance(declarations, dict) and any(
            isinstance(value, str) and ";" in value for value in declarations.values()
        ):
            return ["requires 版本约束不支持环境标记"]
        try:
            direct = required_distributions(recipe)
        except ValueError as error:
            return [str(error)]
    artifacts = recipe["artifacts"]
    precise = recipe.get("platform_matrix") or {}
    arches_by_os = recipe.get("platform_architectures") or {}
    if not isinstance(precise, dict) or not isinstance(arches_by_os, dict):
        return ["平台/架构矩阵必须是对象"]
    global_abis = _global_python_abis(recipe)
    if global_abis is None:
        return ["python_abi 声明非法"]
    for platform in recipe["platforms"]:
        details = precise.get(platform, {}) if precise else {}
        if not isinstance(details, dict):
            errors.append(f"{platform}: 平台矩阵非法")
            continue
        cells = list(details) if precise else arches_by_os.get(platform, recipe["architectures"])
        if not isinstance(cells, list) or not cells:
            errors.append(f"{platform}: 没有可用的架构")
            continue
        for arch in cells:
            cell = details.get(arch, {}) if precise else {}
            if not isinstance(cell, dict):
                errors.append(f"{platform}/{arch}: 构件单元非法")
                continue
            indexes = cell.get("artifacts") or list(range(len(artifacts)))
            if (not isinstance(indexes, list) or
                    any(type(i) is not int or not 0 <= i < len(artifacts) for i in indexes)):
                errors.append(f"{platform}/{arch}: 构件下标非法")
                continue
            cell_abis = cell.get("abi")
            if cell_abis is None:
                cell_abis = []
            if not isinstance(cell_abis, list) or not all(isinstance(tag, str) and tag for tag in cell_abis):
                errors.append(f"{platform}/{arch}: platform_matrix.abi 声明非法")
                continue
            if cell_abis and global_abis:
                declared_abis = [tag for tag in cell_abis if tag in global_abis]
                if not declared_abis:
                    errors.append(f"{platform}/{arch}: python_abi 与 platform_matrix.abi 没有共同 ABI")
                    continue
            else:
                declared_abis = cell_abis or global_abis or [""]
            required: set[str] = set()
            available: dict[str, list[str]] = {}
            direct_wheels: dict[str, list[_DirectWheelPin]] = {}
            for index in indexes:
                item = artifacts[index]
                if platform not in (item.get("platforms") or recipe["platforms"]):
                    continue
                name = str(item.get("filename") or urlsplit(str(item.get("url") or "")).path.rsplit("/", 1)[-1]).lower()
                if not name.endswith(".whl"):
                    continue
                dist = normalize_distribution(name.split("-", 1)[0])
                required.add(dist)
                archs = _arch_from_filename(name)
                wheel_tag = name[:-4].rsplit("-", 1)[-1]
                platform_ok = wheel_tag == "any" or any(token in wheel_tag for token in _PLATFORM_TOKENS.get(platform, ()))
                if platform_ok and (not archs or _norm_arch(arch) in archs or str(arch).lower() == "universal2" and "universal2" in name):
                    available.setdefault(dist, []).append(name)
                # Preserve historical geometry above. A pinned direct wheel
                # selecting zero members is not evidence of an installable role.
                digest = item.get("sha256")
                if (direct and item.get("include") != [] and item.get("format") in (None, "whl")
                        and item.get("filename") is None and isinstance(digest, str)
                        and re.fullmatch(r"[0-9a-fA-F]{64}", digest)):
                    url = str(item.get("url") or "")
                    literal = urlsplit(url).path.rsplit("/", 1)[-1]
                    match = _WHEEL_BASENAME.fullmatch(unquote(literal))
                    if match and literal.endswith(".whl"):
                        wheel_dist = normalize_distribution(match[1])
                        if wheel_dist in direct and _direct_wheel_matches_cell(
                            literal, url, platform, arch, _norm_arch=_norm_arch,
                        ):
                            strip = item.get("strip_components")
                            whole_archive = item.get("include") is None and (
                                strip is None or (type(strip) is int and strip == 0)
                            )
                            direct_wheels.setdefault(wheel_dist, []).append(_DirectWheelPin(
                                literal, match["version"], digest.lower(), item.get("extract_to"), whole_archive,
                            ))
            for abi in dict.fromkeys(declared_abis):
                # Preserve the old no-ABI behavior. These modules ship with Python 3.
                obsolete = {"enum34", "typing"} if not abi or abi.startswith("cp3") else set()
                missing = sorted(
                    dist for dist in required - obsolete
                    if not any(_supports_cpython_wheel_abi(name, abi) for name in available.get(dist, ()))
                )
                coordinate = f"{platform}/{arch}/{abi}" if abi else f"{platform}/{arch}"
                if missing:
                    errors.append(f"{coordinate}: 缺少构件包 {', '.join(missing)}")
                exact_abi = re.fullmatch(r"cp[23][0-9]+", abi)
                selected_direct = {
                    dist: [pin for pin in pins if not abi or (
                        exact_abi and _supports_cpython_wheel_abi(pin.filename, abi)
                    )]
                    for dist, pins in direct_wheels.items()
                    if dist not in obsolete
                }
                missing_direct = sorted(
                    dist for dist in direct - obsolete - set(missing) if not selected_direct.get(dist)
                )
                if missing_direct:
                    errors.append(f"{coordinate}: 缺少直接依赖的固定 wheel {', '.join(missing_direct)}")
                if exact_abi:
                    # Without a declared interpreter, two candidate wheels may
                    # be selected by different interpreters rather than coexist.
                    for dist, pins in sorted(selected_direct.items()):
                        for target, versions in _mixed_direct_releases(pins, platform):
                            errors.append(
                                f"{coordinate}: 直接依赖 {dist} 在 {target} 有不同版本和不同 SHA256 的固定 wheel: {versions}"
                            )
    return errors
