"""Direct consumer declarations, without reading catalogs, grants or plugin code."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .config_defaults import SOURCE_KINDS
from .export_policy import optional_exporters


def _add(refs: dict[str, set[str]], name: Any, role: str) -> None:
    if isinstance(name, str) and name.strip():
        refs.setdefault(name.strip().casefold(), set()).add(role)


def add_extract_references(refs: dict[str, set[str]], options: dict[str, Any], prefix: str) -> None:
    for key in ("parser", "extractor", "mode"):
        _add(refs, options.get(key), prefix + key)


def direct_references(
    source_kind: Any, auth: dict[str, Any], extract: dict[str, Any], transformers: Any, outputs: dict[str, Any],
) -> dict[str, set[str]]:
    """All named slots for runtime selection, including built-ins and optional slots."""
    refs: dict[str, set[str]] = {}
    _add(refs, source_kind, "source.kind")
    _add(refs, auth.get("provider"), "auth.provider")
    add_extract_references(refs, extract, "extract.")
    for item in transformers or []:
        _add(refs, item.get("name") if isinstance(item, dict) else item, "transformers")
    _add(refs, outputs.get("exporter"), "outputs.exporter")
    for name in outputs.get("plugin_exporters", []) or []:
        _add(refs, name, "outputs.plugin_exporters")
    return refs


# Checked against the host-only registry in tests; compiling a plan never builds one.
_BUILTINS = {
    "source.kind": SOURCE_KINDS,
    "extract.mode": {"auto", "html", "json", "oai-pmh", "text", "table"},
    "extract.extractor": {"component-article"},
    "outputs.exporter": {"default"},
    "outputs.plugin_exporters": {"default"},
}


def required_data_plugin_roles(config: Mapping[str, Any]) -> tuple[str, ...]:
    """Static lower bound only. Provider identity, hooks and per-seed overrides need runtime verification."""
    def section(key: str) -> dict[str, Any]:
        value = config.get(key)
        return value if isinstance(value, dict) else {}

    outputs = section("outputs")
    # Authentication is not a data-method slot; it keeps its existing credentials
    # declaration and runtime checks. Never copy that data into role diagnostics.
    refs = direct_references(
        section("source").get("kind"), {}, section("extract"), config.get("transformers"), outputs,
    )
    optional = optional_exporters(outputs)
    # An explicit parser/extractor takes precedence over mode in the extraction pipeline.
    overrides_mode = any({"extract.parser", "extract.extractor"} & roles for roles in refs.values())
    required: set[str] = set()
    for name, roles in refs.items():
        for role in roles:
            if name in _BUILTINS.get(role, set()) or (role == "extract.mode" and overrides_mode):
                continue
            if role == "outputs.plugin_exporters" and (name in optional or section("plugins").get("fail_open") is True):
                continue
            required.add(role)
    return tuple(sorted(required))
