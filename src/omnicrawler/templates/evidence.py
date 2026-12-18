from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from .formal_scope import check_scope

FORMAL_CURSOR = "formal_rest_cursor_v1"


def formal_reference(document: Mapping[str, Any]) -> dict[str, Any] | None:
    metadata = document.get("template")
    reference = metadata.get("acceptance_reference") if isinstance(metadata, dict) else None
    return reference if isinstance(reference, dict) and reference.get("kind") == FORMAL_CURSOR else None


def template_binding(record: Any, parameters: dict[str, Any]) -> dict[str, Any]:
    """Share identity, never raw parameter values or an execution approval."""
    def digest(value: Any) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                         separators=(",", ":"), default=str).encode()).hexdigest()

    return {
        "format": 1,
        "template_id": record.metadata.template_id,
        "template_version": record.metadata.version,
        "template_sha256": digest(dict(record.config)),
        "parameters_sha256": digest(parameters),
        "historical_reference_only": True,
    }


def requires_formal_trial(raw: Mapping[str, Any]) -> bool:
    """Only narrow authority. Historical/trial metadata is not itself a grant or a formal task marker."""
    if formal_reference(raw):
        raise ValueError("请先重新绑定正式方法并另存为新任务")
    extract = raw.get("extract")
    if isinstance(extract, dict) and "paper_metadata" in extract:
        # This explicit metadata workflow needs a new observation after a selection change.
        from ..core.paper_metadata import check_workflow

        check_workflow(dict(raw))
        return True
    project = raw.get("project")
    binding = project.get("template_binding") if isinstance(project, dict) else None
    if not isinstance(binding, dict) or binding.get("kind") != FORMAL_CURSOR:
        return False
    check_scope(dict(raw), binding)
    return True
