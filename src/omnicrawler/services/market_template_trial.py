"""Verify a signed, installed template sample without network or project mutations."""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import uuid4

import yaml

from ..plugins.identity import public_key_bytes_from_pem
from ..plugins.market_eligibility import require_catalog_compatibility
from ..plugins.package_manifest import MANIFEST_NAME, verify_package
from ..templates.template_catalog import TemplateCatalog, TemplateRecord
from .revision_materials import _require_local, read_local_input
from .template_verification import (
    _evaluate_fixture,
    _fixture_outcome,
    _read_bounded,
    _require_fixture_url,
)

SAMPLE_FILES = ("sample/fixture.json", "sample/body.txt", "sample/expected.json")
_EMPTY_CASE = "sample/cases/confirmed_empty"
_SAMPLE_LIMIT = 2 * 1024**2


def _signed_member(root: Path, name: str, files: dict[str, Any]) -> bytes:
    """Capture only role paths chosen by the host, then use the hashed bytes."""
    expected = files.get(name)
    if not isinstance(expected, str):
        raise ValueError("固定样本成员不在已签名目录清单内")
    try:
        raw = read_local_input(root / name, _SAMPLE_LIMIT)
    except (OSError, ValueError, RuntimeError):
        raise ValueError("无法读取已签名固定样本成员") from None
    if expected != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise ValueError("固定样本成员与已签名目录清单不一致")
    return raw


def _sample_json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("固定样本的签名 JSON 声明无效") from None


def _captured_case(
    catalog: TemplateCatalog, record: TemplateRecord, url: str, path: Path, raw: bytes, truth: Any,
    *, values: dict[str, Any], expectation: str, manifest_sha256: str,
) -> dict[str, Any]:
    # The explicit CLI verification command alone writes recommendation history.
    _require_fixture_url(url)
    report = _evaluate_fixture(catalog, record, url, path, raw, truth, values=values, expectation=expectation)
    return _fixture_outcome({**report, "package_manifest_sha256": manifest_sha256})


def sample_present(root: Path) -> bool:
    return all((root / path).is_file() for path in SAMPLE_FILES)


def sample_preview_kind(root: Path) -> str:
    """Cheap display hint only. preview_sample independently verifies the signed package."""
    if not sample_present(root):
        return "missing"
    descriptor = root / SAMPLE_FILES[0]
    try:
        if not descriptor.resolve().is_relative_to(root.resolve()):
            return "invalid"
        data = json.loads(_read_bounded(descriptor))
    except (OSError, ValueError, RecursionError, RuntimeError):
        return "invalid"
    if not isinstance(data, dict) or not isinstance(data.get("url"), str):
        return "invalid"
    kind = data.get("verification_kind", "builtin_processor")  # existing signed samples
    if kind == "specialized":
        return "specialized"
    if kind == "builtin_processor" and data.get("expectation", "positive") == "positive":
        return "builtin_processor"
    return "invalid"


def preview_sample(root: Path, entry: dict[str, Any], trust: str) -> tuple[TemplateCatalog, TemplateRecord, dict[str, Any]]:
    root = root.absolute()
    try:
        _require_local(root)
    except (OSError, ValueError, RuntimeError):
        raise ValueError("固定样本需要本机直连的已安装模板目录") from None
    if not sample_present(root):
        raise FileNotFoundError("没有固定样本，只能查看说明")
    try:
        manifest_raw = read_local_input(root / MANIFEST_NAME, _SAMPLE_LIMIT)
        verified = verify_package(root, maintainer_public_key=public_key_bytes_from_pem(trust), require_maintainer=True)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        raise ValueError("无法核验已安装固定样本的整包签名") from None
    if (
        verified.package_type != "template"
        or (verified.package_id, verified.version, verified.manifest_sha256)
        != (entry.get("id"), entry.get("version"), entry.get("package_manifest_sha256"))
        or hashlib.sha256(manifest_raw).hexdigest() != verified.manifest_sha256
        or ("creator_fingerprint" in entry and entry["creator_fingerprint"] != verified.creator.key_fingerprint)
    ):
        raise ValueError("已安装样本与所选目录版本不一致")
    require_catalog_compatibility(entry, known=True)
    manifest = _sample_json(manifest_raw)
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict):
        raise ValueError("固定样本签名目录清单无效")

    descriptor = _sample_json(_signed_member(root, SAMPLE_FILES[0], files))
    if not isinstance(descriptor, dict) or not isinstance(descriptor.get("url"), str):
        raise ValueError("样本描述缺少 URL")
    kind = descriptor.get("verification_kind", "builtin_processor")
    if kind == "specialized":
        raise ValueError("此样本需要专项验收（专用处理器、插件或附件），不支持内置 HTML/JSON 预览")
    if kind != "builtin_processor" or descriptor.get("expectation", "positive") != "positive":
        raise ValueError("基本预览必须包含内置处理器的正向样本")
    has_empty_case = descriptor.get("confirmed_empty_case", False)
    if type(has_empty_case) is not bool:
        raise ValueError("confirmed_empty_case 必须是布尔值")
    values = descriptor.get("parameters", {})
    if not isinstance(values, dict):
        raise ValueError("固定样本参数必须是键值对象")
    catalog = TemplateCatalog(root)
    template_raw = _signed_member(root, "template.yaml", files)
    try:
        record = catalog._read_record(root, root / "template.yaml", True, yaml_text=template_raw.decode("utf-8"))
    except (ValueError, OSError, RuntimeError, TypeError, KeyError, AttributeError):
        raise ValueError("已安装的签名模板声明无效") from None
    if (record is None or record.path != root / "template.yaml"
            or (record.metadata.template_id, record.metadata.version) != (verified.package_id, verified.version)):
        raise ValueError("已安装的模板声明与目录不一致")
    url = descriptor["url"]
    _require_fixture_url(url)
    payload = _signed_member(root, SAMPLE_FILES[1], files)
    truth = _sample_json(_signed_member(root, SAMPLE_FILES[2], files))
    result = _captured_case(
        catalog, record, url, root / SAMPLE_FILES[1], payload, truth,
        values=values, expectation="positive", manifest_sha256=verified.manifest_sha256,
    )
    if result["ok"] and has_empty_case:
        marker = _sample_json(_signed_member(root, f"{_EMPTY_CASE}/fixture.json", files))
        if not isinstance(marker, dict) or marker.get("expectation") != "confirmed_empty":
            raise ValueError("缺少确证空集样本声明")
        if marker.get("url") != url or marker.get("parameters", {}) != values:
            raise ValueError("空集样本应与正例使用相同 URL 和参数")
        empty_input = f"{_EMPTY_CASE}/body.txt"
        secondary = _captured_case(
            catalog, record, url, root / empty_input, _signed_member(root, empty_input, files),
            _sample_json(_signed_member(root, f"{_EMPTY_CASE}/expected.json", files)),
            values=values, expectation="confirmed_empty", manifest_sha256=verified.manifest_sha256,
        )
        result["confirmed_empty_case"] = secondary
        if not secondary["ok"]:
            result.update(ok=False, status="failed", verification="unverified",
                          diagnostic="confirmed_empty_case_failed",
                          next_action="review_fields_or_try_generic_template")
    if result["ok"]:
        result["preview"] = json.dumps(truth[:5], ensure_ascii=False, indent=2)[:4000]
    return catalog, record, result


def write_new_draft(path: Path, rendered: dict[str, Any]) -> None:
    # Imported templates must not reuse another task's identity or workspace.
    project = dict(rendered.get("project") or {})
    project.pop("task_id", None)
    project["workspace"] = f"work/draft-{uuid4().hex[:16]}"
    outputs = {**(rendered.get("outputs") or {}), "privacy": {}}
    output = yaml.safe_dump({**rendered, "project": project, "outputs": outputs}, sort_keys=False, allow_unicode=True)
    _publish_new_draft(path, output.encode("utf-8"))


def _publish_new_draft(path: Path, data: bytes) -> None:
    """Close an owned sibling before making the final name visible."""
    directory = path.parent.resolve(strict=True)
    destination = directory / path.name  # do not resolve the final leaf
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(path)
    with NamedTemporaryFile(dir=directory, prefix=".draft-", suffix=".tmp", delete=False) as stream:
        staging = Path(stream.name)
        identity = None
        try:
            identity = os.fstat(stream.fileno())
            if stream.write(data) != len(data):
                raise OSError("草稿写入不完整")
            stream.close()
            if not _same_draft_staging(staging, identity) or path.parent.resolve(strict=True) != directory:
                raise ValueError("草稿暂存路径或目标目录已变化")
            if os.name == "nt":
                staging.rename(destination)  # Windows rename refuses an existing destination.
            else:
                os.link(staging, destination, follow_symlinks=False)
        finally:
            # A cleanup failure must not turn a published draft into an apparent save failure.
            # Never remove the final name or a staging name already taken by another file.
            with suppress(OSError):
                stream.close()
                if identity is not None and _same_draft_staging(staging, identity):
                    staging.unlink(missing_ok=True)


def _same_draft_staging(staging: Path, identity: os.stat_result) -> bool:
    try:
        return (staging.parent.resolve(strict=True) == staging.parent
                and os.path.samestat(identity, staging.stat(follow_symlinks=False)))
    except OSError:
        return False
