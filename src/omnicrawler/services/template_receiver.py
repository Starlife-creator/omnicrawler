"""Prepare a separate receiver task without reading the active task or granting access."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from ..core.config import load_config
from ..core.config_loader import parse_yaml_mapping
from ..core.utils import json_text
from ..templates.evidence import formal_reference, template_binding
from ..templates.template_catalog import TemplateCatalog, TemplateRecord


def receiver_inputs(record: TemplateRecord) -> dict[str, Any]:
    """Only mandatory blank slots; passing initial={} alone would honor template defaults."""
    slots = dict(record.metadata.placeholders)
    if not formal_reference(record.config) or not {"seed_url_1", "approved_domain"} <= slots.keys():
        raise ValueError("请先选择有效的正式方法")
    for key, spec in slots.items():
        kinds = ("integer", "string") if str(key).startswith("param_") else ("string",)
        if (not isinstance(spec, dict) or set(spec) != {"required", "type"}
                or spec["required"] is not True or spec["type"] not in kinds):
            raise ValueError("请手动填写原接口、授权域名和业务参数，不接受预设值")
    return slots


def render_task(catalog: TemplateCatalog, record: TemplateRecord, parameters: dict[str, Any],
                target: Path, *, force: bool = False) -> dict[str, Any]:
    """One strict renderer for CLI and a separately saved GUI draft. Never look up the ID again."""
    reference = formal_reference(record.config)
    if reference:
        if force:
            raise ValueError("接收正式方法时须创建新任务，不能覆盖旧任务")
        if parameters.keys() != receiver_inputs(record).keys():
            raise ValueError("请逐项填写原接口、授权域名和业务参数")
    task = catalog.render(record, parameters, strict=True)
    binding = template_binding(record, parameters)
    if reference:
        from ..templates.formal_capture import check_projection, check_rebinding

        check_rebinding(task, reference, dict(record.config))
        check_projection(task, dict(record.config), target)
        binding.update(kind=reference["kind"], method_sha256=reference["method_sha256"],
                       endpoint_sha256=reference["endpoint_sha256"])
    task.setdefault("project", {}).update(template_id=record.metadata.template_id, template_binding=binding)
    return task


@dataclass(frozen=True)
class ReceiverDraft:
    source: Path
    destination: Path
    workspace: Path
    endpoint: str
    max_pages: int
    _document: str = field(repr=False)
    _payload: bytes = field(repr=False)


def _check_selection(source: Path, document: str) -> None:
    if source.is_symlink() or not source.is_file() or json_text(parse_yaml_mapping(source)) != document:
        raise ValueError("所选方法已变更，请重新选择并核对")


def prepare_receiver(catalog: TemplateCatalog, record: TemplateRecord, parameters: dict[str, Any],
                     destination: Path, *, current_workspace: Path) -> ReceiverDraft:
    """No merge, editor mutation, workspace creation or requests while the dialogs are open."""
    if not formal_reference(record.config):
        raise ValueError("请先选择正式方法")
    source = record.path
    document = json_text(dict(record.config))
    _check_selection(source, document)
    target = destination.expanduser().absolute()
    if (target.suffix.lower() not in {".yaml", ".yml"} or not target.parent.is_dir()
            or target.resolve() != target or target.exists() or target.is_symlink()
            or target.is_relative_to(current_workspace.resolve())):
        raise ValueError("请在原工作区之外选择尚不存在的 YAML 文件")
    task = render_task(catalog, record, parameters, target)
    project = task["project"]
    # GUI save, trial and worker snapshot resolve relative paths from different directories.
    workspace = target.parent / Path(project["workspace"]).name
    identity = uuid4()
    project.update(workspace=str(workspace), task_id=str(identity), name="cursor_" + identity.hex)
    text = yaml.safe_dump(task, allow_unicode=True, sort_keys=False)
    config = load_config(target, yaml_text=text)
    if config.workspace != workspace or workspace.exists() or workspace.is_symlink():
        raise ValueError("需要全新空工作区")
    return ReceiverDraft(source, target, workspace, task["source"]["seeds"][0],
                         task["crawl"]["max_pages"], document, text.encode("utf-8"))


def save_receiver(draft: ReceiverDraft, *, access_confirmed: bool) -> Path:
    """Require a new receiver decision; neither the author nor a stored trial can grant it."""
    from ..commands.init_project import _create_once

    if access_confirmed is not True:
        raise ValueError("请先独立确认此接口的访问授权")
    _check_selection(draft.source, draft._document)
    if draft.destination.parent.resolve() != draft.destination.parent:
        raise ValueError("目标目录已变更，请重新选择")
    draft.workspace.mkdir(mode=0o700, exist_ok=False)
    try:
        _create_once(draft.destination, draft._payload)
    except OSError:
        with contextlib.suppress(OSError):
            draft.workspace.rmdir()  # Only remove our own empty directory.
        raise
    return draft.destination
