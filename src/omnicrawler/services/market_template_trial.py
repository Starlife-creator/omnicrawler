"""Verify a signed, installed template sample without network or project mutations."""
from __future__ import annotations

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
from ..plugins.package_manifest import verify_package
from ..templates.template_catalog import TemplateCatalog, TemplateRecord
from ..templates.verification import VerificationStore
from .template_verification import _read_bounded, _verify_fixture_case, verify_fixture

SAMPLE_FILES = ("sample/fixture.json", "sample/body.txt", "sample/expected.json")


class _TransientVerification(VerificationStore):
    def __init__(self) -> None:
        pass

    def record(self, report: dict[str, Any]) -> None:
        # Marketplace previews should never affect persistent recommendation history.
        pass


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
    if not sample_present(root):
        raise FileNotFoundError("没有固定样本，只能查看说明")
    verified = verify_package(root, maintainer_public_key=public_key_bytes_from_pem(trust), require_maintainer=True)
    if (
        verified.package_type != "template"
        or (verified.package_id, verified.version, verified.manifest_sha256)
        != (entry.get("id"), entry.get("version"), entry.get("package_manifest_sha256"))
    ):
        raise ValueError("已安装样本与所选目录版本不一致")
    require_catalog_compatibility(entry, known=True)
    descriptor = json.loads(_read_bounded(root / SAMPLE_FILES[0]))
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
    record = catalog.get(verified.package_id)
    if record is None or record.path.resolve() != (root / "template.yaml").resolve():
        raise ValueError("已安装的模板声明与目录不一致")
    result = verify_fixture(
        catalog, verified.package_id, descriptor["url"], root / SAMPLE_FILES[1], root / SAMPLE_FILES[2],
        values=values, store=_TransientVerification(),
    )
    if result["ok"] and has_empty_case:
        # The path is a fixed package member, never a path supplied by a descriptor.
        # verify_package above binds the exact payload set, including this extra case.
        case = root / "sample" / "cases" / "confirmed_empty"
        marker = json.loads(_read_bounded(case / "fixture.json"))
        if not isinstance(marker, dict) or marker.get("expectation") != "confirmed_empty":
            raise ValueError("缺少确证空集样本声明")
        if marker.get("url") != descriptor["url"] or marker.get("parameters", {}) != values:
            raise ValueError("空集样本应与正例使用相同 URL 和参数")
        secondary = _verify_fixture_case(
            catalog, verified.package_id, descriptor["url"], case / "body.txt", case / "expected.json",
            values=values, store=_TransientVerification(), expectation="confirmed_empty",
        )
        result["confirmed_empty_case"] = secondary
        if not secondary["ok"]:
            result.update(ok=False, status="failed", verification="unverified",
                          diagnostic="confirmed_empty_case_failed",
                          next_action="review_fields_or_try_generic_template")
    if result["ok"]:
        examples = json.loads(_read_bounded(root / SAMPLE_FILES[2]))[:5]
        result["preview"] = json.dumps(examples, ensure_ascii=False, indent=2)[:4000]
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
