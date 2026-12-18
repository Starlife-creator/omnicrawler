"""Prepare a separate receiver task without reading the active task or granting access."""
from __future__ import annotations

import contextlib
import copy
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import yaml

from ..core import paper_metadata
from ..core.config import load_config
from ..core.config_loader import parse_yaml_mapping
from ..core.errors import ParameterValidationError
from ..core.utils import json_text
from ..templates.evidence import formal_reference, template_binding
from ..templates.parameters import validate_parameters
from ..templates.template_catalog import (
    PLACEHOLDER_RE,
    TemplateCatalog,
    TemplateRecord,
    bundled_template_catalog,
)


@dataclass(frozen=True)
class BuiltinMethod:
    """Only these narrowly declared selections may change on the same task."""

    leaf: str
    declarations: dict[str, Any]


def builtin_method(record: TemplateRecord) -> BuiltinMethod | None:
    # A catalog discovered at an arbitrary root can also claim builtin.
    root = Path(__file__).resolve().parents[1] / "templates" / "scenarios"
    if record.path.parent != root or record.path.is_symlink():
        return None
    source, extract = record.config.get("source"), record.config.get("extract")
    if not isinstance(source, dict) or not isinstance(extract, dict) or source.get("seeds") != ["{{seed_url}}"]:
        return None
    declared = record.metadata.placeholders
    seed_spec = declared.get("seed_url")
    if (not isinstance(seed_spec, dict) or set(seed_spec) - {"type", "required", "label"}
            or seed_spec.get("type") != "string" or seed_spec.get("required") is not True):
        return None
    remainder = {key: value for key, value in record.config.items() if key != "template"}
    occurrences = sorted(_placeholder_use(remainder))
    mode = source.get("kind"), extract.get("mode")
    if record.metadata.template_id == paper_metadata.TEMPLATE_ID:
        names = paper_metadata.PARAMETERS
        if (mode != ("rest", "json") or set(declared) != {"seed_url", *names}
                or extract.get(paper_metadata.FILTER_KEY) != {key: "{{" + key + "}}" for key in names}
                or occurrences != sorted(declared)):
            return None
        for key, kind in zip(names, ("string", "string", "array"), strict=True):
            spec = declared[key]
            if (not isinstance(spec, dict) or set(spec) - {"type", "required", "label", "description"}
                    or spec.get("type") != kind or spec.get("required") is not True):
                return None
        return BuiltinMethod(paper_metadata.FILTER_KEY, {key: dict(declared[key]) for key in names})
    source_kind, extract_mode = mode
    if not isinstance(source_kind, str) or not isinstance(extract_mode, str):
        return None
    shape = {
        ("rest", "json"): ("item_path", r"\$\.[A-Za-z_][A-Za-z_0-9]*\[\*\]"),
        ("crawl", "html"): ("item_selector", r"(?:\.[A-Za-z_][A-Za-z_0-9-]*){1,4}"),
    }.get((source_kind, extract_mode))
    if shape is None:
        return None
    leaf, grammar = shape
    value = extract.get(leaf)
    match = PLACEHOLDER_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    name = match.group(1)
    parameter = declared.get(name)
    if name == "seed_url" or set(declared) != {"seed_url", name} or not isinstance(parameter, dict):
        return None
    choices = parameter.get("enum")
    if (set(parameter) - {"type", "required", "label", "default", "enum", "enum_labels"}
            or parameter.get("type") != "string" or parameter.get("required") is not True
            or not isinstance(choices, list) or not 1 <= len(choices) <= 16
            or any(not isinstance(choice, str) or len(choice) > 128 or not re.fullmatch(grammar, choice)
                   for choice in choices)
            or len(set(choices)) != len(choices) or parameter.get("default") not in choices):
        return None
    labels = parameter.get("enum_labels")
    if (not isinstance(labels, dict) or set(labels) != set(choices)
            or any(not isinstance(label, str) or not label.strip() or len(label) > 80
                   or not label.isprintable() for label in labels.values())
            or occurrences != sorted(declared)):
        return None
    return BuiltinMethod(leaf, {name: dict(parameter)})


def _placeholder_use(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for child in value.values():
            yield from _placeholder_use(child)
    elif isinstance(value, list):
        for child in value:
            yield from _placeholder_use(child)
    elif isinstance(value, str):
        yield from PLACEHOLDER_RE.findall(value)


def normalize_method_edits(method: BuiltinMethod, values: Mapping[str, Any]) -> dict[str, Any]:
    if set(values) - method.declarations.keys():
        raise ValueError("内置方法含未声明的参数")
    normalized = validate_parameters(method.declarations, values, strict=True)
    return paper_metadata.normalize_filter(normalized) if method.leaf == paper_metadata.FILTER_KEY else normalized


def normalize_method_inputs(record: TemplateRecord, method: BuiltinMethod,
                            values: Mapping[str, Any]) -> dict[str, Any]:
    if set(values) - record.metadata.placeholders.keys():
        raise ValueError("内置方法含未声明的参数")
    values = validate_parameters(record.metadata.placeholders, values, strict=True)
    seed = values["seed_url"].strip()
    try:
        origin = urlsplit(seed)
        if (origin.scheme not in {"http", "https"} or not origin.hostname
                or origin.username is not None or origin.password is not None
                or origin.fragment or any(not c.isprintable() or c.isspace() for c in seed)):
            raise ValueError
        _ = origin.port
    except ValueError:
        raise ParameterValidationError("seed_url", "内置方法入口须为不嵌凭据的 HTTP(S) 地址") from None
    edits = {key: values[key] for key in method.declarations}
    return {"seed_url": seed, **normalize_method_edits(method, edits)}


def render_builtin_method(template_id: str, parameters: Mapping[str, Any]) -> dict[str, Any]:
    """Render one supported bundled method. Does not save or grant access."""
    catalog = bundled_template_catalog()
    record = catalog.get(template_id)
    if record is None or builtin_method(record) is None:
        raise ValueError("不支持的内置方法")
    return render_task(catalog, record, dict(parameters), Path.cwd())


def bound_method_parameters(current: dict[str, Any]) -> tuple[BuiltinMethod, dict[str, Any]] | None:
    """Recover current inputs from exact persisted provenance; never restore old defaults."""
    binding = _bound_method(current)
    return (binding[1], {key: binding[2][key] for key in binding[1].declarations}) if binding is not None else None


def _bound_method(
    current: dict[str, Any],
) -> tuple[TemplateRecord, BuiltinMethod, dict[str, Any]] | None:
    project, source, extract = (current.get(key) for key in ("project", "source", "extract"))
    if not (isinstance(project, dict) and isinstance(source, dict) and isinstance(extract, dict)):
        return None
    binding, name = project.get("template_binding"), project.get("template_id")
    if (not isinstance(binding, dict) or type(binding.get("method_contract")) is not int
            or binding["method_contract"] != 1 or not isinstance(name, str)):
        return None
    record = bundled_template_catalog().get(name)
    method = builtin_method(record) if record is not None else None
    if record is None or method is None:
        return None
    seeds, selected = source.get("seeds"), extract.get(method.leaf)
    if (not isinstance(seeds, list) or len(seeds) != 1 or not isinstance(seeds[0], str)
            or source.get("kind") != record.config["source"]["kind"]
            or extract.get("mode") != record.config["extract"]["mode"]):
        return None
    if method.leaf == paper_metadata.FILTER_KEY:
        edits = selected if isinstance(selected, dict) else {}
    else:
        if not isinstance(selected, str):
            return None
        edits = {next(iter(method.declarations)): selected}
    try:
        if set(edits) != method.declarations.keys():
            return None
        parameters = normalize_method_inputs(record, method, {"seed_url": seeds[0], **edits})
    except ValueError:
        return None
    # The live surface must already contain normalized inputs. Do not repair a
    # manual YAML edit without first making its actual scope visible to the user.
    if parameters["seed_url"] != seeds[0] or any(parameters[key] != value for key, value in edits.items()):
        return None
    revision = binding.get("method_revision")
    if not isinstance(revision, str) or not (revision == "initial" or re.fullmatch(r"[a-f0-9]{32}", revision)):
        return None
    expected = template_binding(record, parameters)
    expected.update(method_contract=1, method_revision=revision)
    if binding != expected:
        return None
    return record, method, parameters


def update_builtin_method(current: dict[str, Any], selection: Mapping[str, Any]) -> dict[str, Any]:
    """Change only declared selections/provenance, not seeds, rights or other fields."""
    bound = _bound_method(current)
    if bound is None:
        raise ValueError("当前任务未绑定到可核对的内置方法，不能更改选择方式")
    record, method, parameters = bound
    edited = normalize_method_edits(method, selection)
    if all(parameters[key] == value for key, value in edited.items()):
        return copy.deepcopy(current)
    parameters.update(edited)
    rendered = render_task(bundled_template_catalog(), record, parameters, Path.cwd())
    after = copy.deepcopy(current)
    after["extract"][method.leaf] = rendered["extract"][method.leaf]
    after["project"]["template_binding"] = rendered["project"]["template_binding"]
    # Picking A again cannot resurrect the old A's exact saved-plan digest.
    after["project"]["template_binding"]["method_revision"] = uuid4().hex
    return after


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
    method = builtin_method(record)
    if method is not None:
        parameters = normalize_method_inputs(record, method, parameters)
    task = catalog.render(record, parameters, strict=True)
    binding = template_binding(record, parameters)
    if method is not None:
        binding.update(method_contract=1, method_revision=uuid4().hex if force else "initial")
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
