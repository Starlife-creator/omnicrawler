"""Verify a signed, installed template sample without network or project mutations."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from ..plugins.identity import public_key_bytes_from_pem
from ..plugins.market_eligibility import require_catalog_compatibility
from ..plugins.package_manifest import verify_package
from ..templates.template_catalog import TemplateCatalog, TemplateRecord
from ..templates.verification import VerificationStore
from .template_verification import _read_bounded, verify_fixture

SAMPLE_FILES = ("sample/fixture.json", "sample/body.txt", "sample/expected.json")


class _TransientVerification(VerificationStore):
    def __init__(self) -> None:
        pass

    def record(self, report: dict[str, Any]) -> None:
        # Marketplace previews should never affect persistent recommendation history.
        pass


def sample_present(root: Path) -> bool:
    return all((root / path).is_file() for path in SAMPLE_FILES)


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
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(output)
