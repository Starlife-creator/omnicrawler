from __future__ import annotations

import hashlib
import json
import platform
import sqlite3
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from .._version import __version__
from ..core.config import AppConfig
from .atomic_output import atomic_output

MANIFEST_NAME = "omnicrawler-package.json"
# P9-A1（B08-007）：扩展非标准连接串键名——研究包默认即分享，凭据可能藏在
# jdbc:/dsn/db_url 等键下而键名不含传统敏感词。注意不放 "url"/"uri" 这类宽泛键：
# 正常网页 URL 字段太多，应保留信息，仅由值级 redact_url 隐藏内嵌凭据。
_SENSITIVE = (
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "cookie",
    "proxy",
    "api_key",
    "api-key",
    "access_key",
    # ★ 2026-12-03：同上一个道理 —— 下划线写法命中不了连字符形式。
    #   实测：`{"access-key": "sk-3"}` 在研究包里**原样存留**。
    "access-key",    "client_secret",
    "conn",
    "connection",
    "dsn",
    "db_url",
    "database_url",
    "jdbc",
    "endpoint",
)


# B08-007：值内嵌 URL 凭据也须脱敏——研究包默认即分享，
# 凭据可能藏在 jdbc:/http 连接串里而键名不含敏感词。P9-A1 起统一用共享工具。
#
# ★★ 2026-12-03（实测）：用 `redact_url` 只能挡 `user:pass@host`，
#   **查询参数里的凭据原样写进研究包**（研究包是默认要分享出去的）：
#
#       source.seeds[0] = "https://example.com/x?api_key=tok_RP_LEAK"
#       config.redacted.yaml -> …?api_key=tok_RP_LEAK   ← 漏
#
#   换成严格的那个。
from ..security.redaction import redact_log_text as _redact_url


def _redact(value: Any, key: str = "") -> Any:
    normalized_key = key.casefold().replace(" ", "_")
    if any(marker in normalized_key for marker in _SENSITIVE) and value not in (None, "", [], {}):
        return "<redacted; restore through secret:// or environment variable>"
    if isinstance(value, dict):
        return {str(name): _redact(item, str(name)) for name, item in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _redact_url(value)
    return value


def _sqlite_snapshot(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(source)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _write_member(archive: zipfile.ZipFile, name: str, value: bytes | Path) -> str:
    """Hash the bytes written, not an earlier reading of a mutable output."""
    if isinstance(value, bytes):
        archive.writestr(name, value)
        return hashlib.sha256(value).hexdigest()
    digest = hashlib.sha256()
    with value.open("rb") as source, archive.open(name, "w") as member:
        while block := source.read(1024 * 1024):
            member.write(block)
            digest.update(block)
    return digest.hexdigest()


def create_research_package(
    config: AppConfig,
    target: Path,
    *,
    include_raw: bool = False,
    include_artifacts: bool = False,
) -> dict[str, Any]:
    """Create a checksum-verified, secret-redacted package for research reproduction."""

    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    entries: dict[str, bytes | Path] = {}
    try:
        source_config = yaml.safe_load(config.path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        source_config = config.raw
    safe_config = _redact(source_config)
    if not isinstance(safe_config, dict) or not isinstance(safe_config.get("project", {}), dict):
        raise ValueError("研究包源配置及 project 段必须为映射")
    # The archive always puts the SQLite snapshot and output next to this config.
    # Pin root as well as workspace so an unrelated ancestor pyproject cannot take precedence.
    restored_config = {**safe_config, "project": {**safe_config.get("project", {}), "root": ".", "workspace": "."}}
    for name, definition in [
        ("config.redacted.yaml", restored_config), ("config.source.redacted.yaml", safe_config),
    ]:
        entries[f"project/{name}"] = yaml.safe_dump(definition, allow_unicode=True, sort_keys=False).encode("utf-8")
    environment = {
        "omnicrawler_version": __version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
            "created_at": datetime.now(UTC).isoformat(),
    }
    entries["project/environment.json"] = json.dumps(
        environment, ensure_ascii=False, indent=2
    ).encode("utf-8")
    output = config.workspace / "output"
    if output.is_dir():
        for path in sorted(output.rglob("*")):
            if path.is_file():
                entries[f"project/output/{path.relative_to(output).as_posix()}"] = path
    for path in sorted((config.root / "plugins").rglob("*")) if (config.root / "plugins").is_dir() else []:
        if path.is_file() and "__pycache__" not in path.parts:
            entries[f"project/plugins/{path.relative_to(config.root / 'plugins').as_posix()}"] = path
    for folder, enabled in (("raw", include_raw), ("artifacts", include_artifacts)):
        source = config.workspace / folder
        if enabled and source.is_dir():
            for path in sorted(source.rglob("*")):
                if path.is_file():
                    entries[f"project/{folder}/{path.relative_to(source).as_posix()}"] = path

    # Inventory is fixed before staging so the temporary sibling is never included.
    with atomic_output(target, {}) as staged, tempfile.TemporaryDirectory(prefix="omnicrawler-package-") as temporary:
        snapshot = Path(temporary) / "state.sqlite3"
        state_path = config.workspace / "state.sqlite3"
        if state_path.is_file():
            _sqlite_snapshot(state_path, snapshot)
            entries["project/state.sqlite3"] = snapshot
        readme = (
            b"OmniCrawler research reproduction package\n\n"
            b"Use an installed OmniCrawler from the restored directory.\n"
            b"The manifest contains SHA-256 hashes for integrity verification.\n"
            b"Inspect the restored workspace:\n  omnicrawler status -c project/config.redacted.yaml\n"
            b"config.redacted.yaml uses the packaged project/ directory as its root and workspace.\n"
            b"project/config.source.redacted.yaml preserves the redacted source settings for reference only.\n"
            b"Before any new run, review paths, original inputs, optional plugins and required credentials.\n"
            b"Inputs and machine-specific resources are not automatically relocated.\n"
        )
        entries["README.txt"] = readme + (
            b"After that review, work on a copy if you intend to resume:\n  "
            b"omnicrawler resume -c project/config.redacted.yaml\n"
            if snapshot.is_file() else b"No state database was included; there is no archived run to resume.\n"
        )
        with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            hashes = {
                name: _write_member(archive, name, value)
                for name, value in entries.items()
                if not isinstance(value, Path) or value.resolve() != target
            }
            manifest = {
                "format": 1,
                "kind": "research-reproduction",
                "created_at": environment["created_at"],
                "include_raw": include_raw,
                "include_artifacts": include_artifacts,
                "files": hashes,
            }
            archive.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2))
        package_digest = _sha256(staged)
    return {"created": str(target), "files": len(hashes), "sha256": package_digest}


def create_backup(config: AppConfig, target: Path, *, include_raw: bool = False) -> dict[str, Any]:
    return create_research_package(
        config,
        target,
        include_raw=include_raw,
        include_artifacts=True,
    )


def restore_package(package: Path, target: Path) -> dict[str, Any]:
    package = package.resolve()
    target = target.resolve()
    target.mkdir(parents=True, exist_ok=True)
    if any(target.iterdir()):
        raise FileExistsError("Restore target must be an empty directory")
    with zipfile.ZipFile(package) as archive:
        manifest = json.loads(archive.read(MANIFEST_NAME))
        files = manifest.get("files", {})
        if not isinstance(files, dict):
            raise ValueError("Invalid package manifest")
        prepared: list[tuple[Path, bytes]] = []
        for name, expected in files.items():
            pure = PurePosixPath(name)
            if pure.is_absolute() or ".." in pure.parts:
                raise ValueError(f"Unsafe package path: {name}")
            payload = archive.read(name)
            if hashlib.sha256(payload).hexdigest() != expected:
                raise ValueError(f"Checksum mismatch: {name}")
            destination = (target / Path(*pure.parts)).resolve()
            if destination != target and target not in destination.parents:
                raise ValueError(f"Unsafe restore destination: {name}")
            prepared.append((destination, payload))
        for destination, payload in prepared:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payload)
    return {"restored": str(target), "files": len(prepared), "verified": True}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
