"""Explicit host-native aliasing for one bounded, local HTML response."""
from __future__ import annotations

import re
from dataclasses import replace
from typing import TYPE_CHECKING

from .errors import ExtractionError

if TYPE_CHECKING:
    from ..state import StateStore
    from .config import AppConfig
    from .models import CrawlRequest, ExtractedRecord, FetchResult

NAME = "builtin.copy_missing_alias"
_FIELD = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,63}")
_RESERVED_TARGETS = {"record_id", "run_id", "source_url", "record_type", "created_at", "plugin_record_key"}
_MAX_ROWS = 128
_MAX_TEXT_BYTES = 1024


class AliasRejectedError(ExtractionError):
    """Fail the fresh run before ordinary delivery; not a fetch retry."""

    suggestion = "Check the selected local file and the declared source/target fields before a new run."


def selected_alias(item: object) -> bool:
    # An old matching plugin name without the explicit host namespace remains a plugin.
    return isinstance(item, dict) and item.get("builtin") is True and item.get("name") == NAME


class BuiltinAlias:
    def __init__(self, config: AppConfig, item: dict) -> None:
        from ..sources.local_files import seed

        options = item.get("options")
        if set(item) != {"name", "builtin", "options"} or not isinstance(options, dict) or set(options) != {"source", "target"}:
            raise AliasRejectedError("builtin.copy_missing_alias requires exactly source and target")
        source, target = options["source"], options["target"]
        if (not all(type(name) is str and _FIELD.fullmatch(name) for name in (source, target))
                or source.casefold() == target.casefold() or target.casefold() in _RESERVED_TARGETS):
            raise AliasRejectedError("builtin.copy_missing_alias requires distinct plain field names")
        extract, crawl = config.section("extract"), config.section("crawl")
        fields = extract.get("fields")
        storage = config.section("storage")
        if (config.trial or config.source_kind != "file"
                or extract.get("mode") != "html" or extract.get("parser") or extract.get("extractor")
                or extract.get("scene") or "plugin_batch" in extract
                or not isinstance(fields, dict) or source not in fields
                or any(str(field).casefold() == target.casefold() for field in fields)
                or config.section("source").get("seed_template_overrides")
                or crawl.get("max_depth") != 0 or crawl.get("max_pages") != 1
                or config.section("auth").get("provider")
                or config.section("egress").get("enabled") is not False
                or config.section("outputs").get("exporter", "default") != "default"
                or config.section("outputs").get("plugin_exporters")
                or config.section("processors").get("pdf", {}).get("enabled")
                or config.section("download").get("verified_pdf_manifest")
                or config.section("updates").get("notifications", {}).get("enabled")
                or config.section("updates").get("notifications", {}).get("include_removed")
                or storage.get("records", {}).get("backends") or storage.get("working_records_enabled")):
            raise AliasRejectedError("builtin.copy_missing_alias requires a fresh one-page native local HTML task")
        requests = seed(config)
        if (len(config.section("source")["local_files"]) != 1 or len(requests) != 1
                or not requests[0].url.casefold().endswith((".html", ".htm"))):
            raise AliasRejectedError("builtin.copy_missing_alias requires one explicitly listed HTML input")
        self._fingerprint = requests[0].fingerprint
        self._url = requests[0].url
        self._source = source
        self._target = target

    def accepts_request(self, request: CrawlRequest) -> bool:
        return request.fingerprint == self._fingerprint and request.url == self._url

    def require_idle_frontier(self, state: StateStore) -> None:
        if state.rows(
            "SELECT 1 FROM frontier WHERE status = 'in_progress' "
            "OR (status = 'pending' AND fingerprint != ?) LIMIT 1",
            (self._fingerprint,),
        ):
            raise AliasRejectedError("builtin.copy_missing_alias refuses unrelated or in-progress queued work")

    def apply(self, result: FetchResult, records: list[ExtractedRecord]) -> list[ExtractedRecord]:
        if (result.meta.get("local_import") is not True or result.final_url != self._url
                or result.request.url != self._url or not 1 <= len(records) <= _MAX_ROWS):
            raise AliasRejectedError("builtin.copy_missing_alias refused input scope or row count")
        for record in records:
            value = record.data.get(self._source)
            if (type(value) is not str or not value.strip()
                    or len(value) > _MAX_TEXT_BYTES
                    or len(value.encode("utf-8")) > _MAX_TEXT_BYTES
                    or any(key.casefold() == self._target.casefold() for key in record.data)
                    or any(key.casefold() == self._target.casefold() for key in record.evidence)):
                raise AliasRejectedError("builtin.copy_missing_alias refused a missing, invalid or occupied field")
        # Never invent source evidence for the alias. Retain the original field
        # evidence and host record metadata; this vector changes only data.
        return [
            replace(record, data={**record.data, self._target: record.data[self._source]})
            for record in records
        ]

    def validate_delivery(self, records: list[ExtractedRecord]) -> None:
        if not records or any(
            type(row.data.get(self._target)) is not str
            or row.data[self._target] != row.data.get(self._source)
            for row in records
        ):
            raise AliasRejectedError("builtin.copy_missing_alias could not preserve the source value for delivery")
