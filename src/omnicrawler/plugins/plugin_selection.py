"""Plan market participation without executing plugin code or granting capabilities."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..core.config import AppConfig
from ..core.export_policy import optional_exporters
from .plugin_contracts import MARKET_DIR_NAME
from .plugin_preflight import _decode_plugin_source, _static_plugin_metadata

# The published 0.9.2 reporter predates hook_scope. Its two callbacks maintain
# only its own source/processor journal. A different entry (even with the same
# ID and version) gets the conservative project-wide subscription by default.
_OWN_JOURNAL_ENTRY = "051c4feae6159c88f1875f5e6c798c09661d249e864dfa139289a3857d4d59a8"


@lru_cache(maxsize=96)
def entry_scope(path: Path, payload: bytes) -> str:
    """Classify only known contract-2 declarations. Never cache trust or grants."""
    from .plugin_router import detect_contract_shape

    source = _decode_plugin_source(path, payload)
    meta = _static_plugin_metadata(path, source)
    if (meta is None or not meta.plugin_types or meta.name != path.parent.name
            or meta.execution_mode != "subprocess" or detect_contract_shape(source) != 2):
        return ""
    if "hook" in meta.plugin_types and meta.hook_scope != "selected":
        if hashlib.sha256(payload).hexdigest() != _OWN_JOURNAL_ENTRY:
            return "automatic"
    return "on_demand"


def task_references(config: Any) -> dict[str, set[str]]:
    """The exact consumer slots read by the pipeline, including per-seed overrides."""
    refs: dict[str, set[str]] = {}

    def add(name: Any, role: str) -> None:
        if isinstance(name, str) and name.strip():
            refs.setdefault(name.strip().casefold(), set()).add(role)

    def extract(options: dict[str, Any], prefix: str) -> None:
        for key in ("parser", "extractor", "mode"):
            add(options.get(key), prefix + key)

    add(getattr(config, "source_kind", ""), "source.kind")
    add(config.section("auth").get("provider"), "auth.provider")
    extract(config.section("extract"), "extract.")
    for item in getattr(config, "raw", {}).get("transformers", []) or []:
        add(item.get("name") if isinstance(item, dict) else item, "transformers")
    outputs = config.section("outputs")
    add(outputs.get("exporter"), "outputs.exporter")
    for name in outputs.get("plugin_exporters", []) or []:
        add(name, "outputs.plugin_exporters")
    overrides = config.section("source").get("seed_template_overrides")
    if isinstance(overrides, dict) and overrides:
        from ..templates.template_catalog import bundled_template_catalog, user_template_dirs

        catalog = bundled_template_catalog(user_template_dirs(config.root))
        for url, template in overrides.items():
            record = catalog.get(str(template).strip())
            if record is not None:
                rendered = catalog.render(record, {"seed_url": url}, strict=False)
                if isinstance(rendered.get("extract"), dict):
                    extract(rendered["extract"], "seed_template_overrides.extract.")
    return refs


class TaskPlugins:
    """A project grant permits a load. A consumer or an automatic hook requires it."""

    def __init__(self, config: Any, verify_entry: Callable[[Path, AppConfig, bytes], None]):
        self.config = config
        self.verify_entry = verify_entry
        self.root = Path(config.root).resolve() / MARKET_DIR_NAME
        plugins = config.section("plugins")
        self.grants = plugins.get("permission_grants") or {}
        enabled = plugins.get("enabled_market_plugins")
        self.enabled = set(enabled) if isinstance(enabled, (list, tuple)) else None
        self.references = task_references(config)
        self.optional = {
            name for name in optional_exporters(config.section("outputs"))
            if self.references.get(name) == {"outputs.plugin_exporters"}
        }

    def scope(self, name: str, entry: Path) -> str:
        if self.enabled is not None and name not in self.enabled:
            return "disabled"
        if name in self.references and name not in self.optional:
            return "required"
        grant = self.grants.get(name, {})
        recorded = grant.get("task_scope") if isinstance(grant, dict) else None
        if recorded == "automatic":
            return "automatic"
        # Legacy, ambiguous or changed declarations are never guessed from the
        # plugin ID or package YAML. Authenticate the exact entry without import.
        # An earlier grant can classify a *refused* unit, never authorize it.
        try:
            payload = entry.read_bytes()
            self.verify_entry(entry, self.config, payload)
            scope = entry_scope(entry, payload)
        except (OSError, TypeError, ValueError, SyntaxError):
            scope = recorded if isinstance(recorded, str) else ""
        if scope != "on_demand":
            return "automatic" if scope == "automatic" else "legacy"
        return "optional" if name in self.optional else "unused"

    def required_guards(self) -> set[str]:
        return {
            name for name, grant in self.grants.items()
            if (self.enabled is None or name in self.enabled)
            and isinstance(grant, dict) and grant.get("task_scope") == "automatic"
        }
