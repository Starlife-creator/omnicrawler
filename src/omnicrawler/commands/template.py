"""模板管理命令：搜索、识别、渲染、校验、打包模板。"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from ..core.utils import atomic_write, atomic_write_text, parse_key_values
from ..services.config_history import ConfigHistory

# ★ 2026-11-27：`inspect_url` 只在 `inspect` 分支用到，改为**用到时**才导入。
#
#   实测 `omnicrawler.sources.site_inspector` 连带 `sources.sources` /
#   `extraction.extractors` / `bs4`，累计约 170 ms。本模块被 `cli._handlers`
#   顶层导入 ⇒ 这一处 eager import 会让**每条 CLI 命令**都付这 170 ms，
#   而 `templates list` / `templates search` 根本不做站点探测。
from ..templates.template_catalog import TemplateProbe, bundled_template_catalog, user_template_dirs
from ..templates.template_diff import compare_template_files, merge_template_files
from ..templates.template_health import TemplatePack, validate_catalog

#: 兼容别名：既有测试与本模块的调用点用 ``_key_values`` 这个名字。
#: 实现在 ``core.utils.parse_key_values``（**单一真源**）—— 此前
#: ``cli/_main.py`` 与这里各有一份逐字节相同的副本，改一处就会漂移。
_key_values = parse_key_values


def _declared_plugins(config: Mapping[str, Any]) -> list[dict[str, str]] | None:
    """Display the author's declaration only. A missing or malformed list is not an empty one."""
    metadata = config.get("template")
    raw = metadata.get("required_plugins") if isinstance(metadata, dict) else None
    if not isinstance(raw, list):
        return None
    requirements = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
            return None
        requirement = {"id": item["id"]}
        if "version" in item:
            if not isinstance(item["version"], str):
                return None
            requirement["version"] = item["version"]
        requirements.append(requirement)
    return requirements


def execute(
    action: str, *,
    query: str = "", category: str = "", tags: list[str] | None = None,
    capabilities: list[str] | None = None,
    url: str = "", headers: list[str] | None = None,
    body_file: str = "", json_file: str = "", limit: int = 5,
    template_id: str = "", sets: list[str] | None = None,
    output: str = "", force: bool = False,
    include_legacy: bool = False,
    pack: str = "", overwrite: bool = False,
    target: str = "",
    timeout: float = 20.0,
    before: str = "", after: str = "",
    base: str = "", user: str = "", update: str = "",
    config: str = "", acceptance: str = "", parameter_file: str = "", run_id: str = "",
    expected: str = "", example_rows: str = "", holdout_rows: str = "",
    request: str = "", draft_out: str = "", name: str = "", workspace: str = "", candidate: str = "",
) -> Any:
    if (request or draft_out) and not example_rows:
        raise ValueError("--request/--draft-out 仅与 --example-rows 合用")
    if example_rows or holdout_rows:
        if action != "recommend" or not example_rows:
            raise ValueError("仅 templates recommend 支持 --example-rows，可另附留出真值")
        if request or draft_out:
            from ..services.example_recommendation import draft_from_examples
            return draft_from_examples(example_rows, request=request, url=url, limit=limit,
                                       draft_out=draft_out, task_name=name, workspace=workspace, candidate=candidate)
        from ..services.example_recommendation import recommend_examples

        return recommend_examples(example_rows, limit=limit, url=url, body_file=body_file, json_file=json_file,
                                  holdout=holdout_rows, headers=headers)
    # B4a：与 GUI 同源发现 <cwd>/templates 与 <cwd>/templates_installed（市场安装模板）
    catalog = bundled_template_catalog(user_template_dirs(Path.cwd()))
    if action == "verify-fixture":
        from ..services.template_verification import verify_fixture
        return verify_fixture(catalog, template_id, url, Path(body_file), Path(expected), values=_key_values(sets or [], "="))
    if action == "verification-history":
        from ..templates.verification import VerificationStore
        return {"template_id": template_id, "checks": VerificationStore().history(template_id)}

    if action == "capture":
        from ..core.config import load_config
        if bool(run_id) == bool(acceptance):
            raise ValueError("请仅指定 --run-id 或 --acceptance 之一")
        if run_id:
            from ..templates.formal_capture import load_public_config, prepare_formal
            from .init_project import _create_once

            if force or parameter_file:
                raise ValueError("正式另存只接受新文件，使用内置绑定槽，不允许 --force 或 --parameters")
            destination = Path(output).expanduser()
            method_bytes, bindings = prepare_formal(
                load_public_config(Path(config)), run_id, destination, template_id=template_id,
            )
            destination = destination.resolve()
            destination.parent.mkdir(parents=True, exist_ok=True)
            _create_once(destination, method_bytes)
            return {"created": str(destination), "template_id": template_id, "historical_reference_only": True,
                    "bindings": bindings, "next": "历史交付不构成访问授权。重新绑定原接口和参数、授权、sample，再 run --require-sample-match"}
        from ..templates.capture import capture
        return capture(load_config(config), Path(acceptance), Path(output), template_id=template_id,
                       parameter_path=Path(parameter_file) if parameter_file else None, force=force)

    if action == "list":
        records = catalog.search(query, category=category, tags=tags or [], capabilities=capabilities or [])
        # 按类别分组
        grouped: dict[str, list[dict[str, Any]]] = {}
        builtin_count = 0
        user_count = 0
        for record in records:
            cat = record.metadata.category or "未分类"
            entry: dict[str, Any] = {
                "id": record.metadata.template_id,
                "name": record.metadata.name,
                "description": record.metadata.description,
                "tags": record.metadata.tags,
                "capabilities": record.metadata.capabilities,
            }
            required = _declared_plugins(record.config)
            if required is not None:
                entry["required_plugins"] = required
            grouped.setdefault(cat, []).append(entry)
            if record.builtin:
                builtin_count += 1
            else:
                user_count += 1
        return {
            "total": len(records),
            "builtin": builtin_count,
            "user": user_count,
            "categories": grouped,
        }
    if action == "recommend":
        parsed_headers = _key_values(headers or [], ":")
        body = Path(body_file).read_text(encoding="utf-8") if body_file else ""
        json_data = json.loads(Path(json_file).read_text(encoding="utf-8")) if json_file else None
        matches = catalog.recommend(TemplateProbe(url, parsed_headers, body, json_data), limit)
        return [
            {
                "id": match.record.metadata.template_id,
                "name": match.record.metadata.name,
                "score": match.score,
                "reasons": match.reasons,
            }
            for match in matches
        ]
    if action == "render":
        parameters = _key_values(sets or [], "=")
        from ..services.template_receiver import render_task

        rendered_record = catalog.get(template_id)
        if rendered_record is None:
            raise KeyError(f"Unknown template: {template_id}")
        target_path = Path(output).expanduser().resolve()
        rendered = render_task(catalog, rendered_record, parameters, target_path, force=force)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        if target_path.exists() and not force:
            raise FileExistsError(f"目标已存在；使用 --force 才会覆盖: {target_path}")
        from ..core.config import load_config
        payload = yaml.safe_dump(rendered, allow_unicode=True, sort_keys=False).encode("utf-8")
        # Validate in the destination directory so relative paths keep their meaning.
        # --force authorizes overwrite, never invalid configuration.
        with tempfile.NamedTemporaryFile(dir=target_path.parent, suffix=".yaml", delete=False) as temporary:
            temporary.write(payload)
            temporary_path = Path(temporary.name)
        try:
            loaded = load_config(temporary_path)
            if target_path.exists():
                ConfigHistory(loaded.root / ".config_history").snapshot(target_path, reason="before_template_render")
            atomic_write(target_path, payload)
        finally:
            temporary_path.unlink(missing_ok=True)
        return {"created": str(target_path), "next": f"omnicrawler validate -c {target_path}"}
    if action == "validate":
        health = validate_catalog(catalog, include_legacy=include_legacy)
        payload = [
            {"id": item.template_id, "ok": item.ok, "errors": item.errors, "warnings": item.warnings}
            for item in health
        ]
        return {"ok": all(item.ok for item in health), "templates": payload}
    if action == "export-pack":
        template_ids = template_id if isinstance(template_id, list) else ([template_id] if template_id else [])
        raw = [catalog.get(tid) for tid in template_ids]
        missing = [tid for tid, rec in zip(template_ids, raw, strict=False) if rec is None]
        if missing:
            raise KeyError(f"模板不存在: {', '.join(missing)}")
        records = [rec for rec in raw if rec is not None]
        target = str(TemplatePack.export(records, Path(output).expanduser().resolve()))
        return {"created": str(target), "templates": [r.metadata.template_id for r in records]}
    if action == "import-pack":
        created = TemplatePack.import_pack(
            Path(pack).expanduser().resolve(), Path(target).expanduser().resolve(), overwrite=overwrite,
        )
        return {"created": [str(p) for p in created]}
    if action == "inspect":
        from ..sources.site_inspector import inspect_url  # 惰性：见文件头说明

        return inspect_url(url, catalog, timeout_seconds=timeout).to_dict()
    if action == "diff":
        return compare_template_files(Path(before), Path(after))
    if action == "merge":
        merged, conflicts = merge_template_files(
            Path(base).expanduser().resolve(), Path(user).expanduser().resolve(),
            Path(update).expanduser().resolve(),
        )
        target_path = Path(output).expanduser().resolve()
        if target_path.exists() and not force:
            raise FileExistsError(f"目标已存在；使用 --force 才会覆盖: {target_path}")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target_path, yaml.safe_dump(merged, allow_unicode=True, sort_keys=False))
        return {"created": str(target_path), "conflicts": [item.to_dict() for item in conflicts]}
    raise ValueError(f"未知模板操作: {action}")
