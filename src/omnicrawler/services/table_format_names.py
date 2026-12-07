"""Table format spellings shared by the host and its CLI, without importing optional backends."""

from __future__ import annotations

TABLE_FORMAT_ALIASES = {".ndjson": ".jsonl", ".db": ".duckdb"}


def normalize_format_spec(value: str | None) -> str:
    """Return a canonical dotted name; an omitted/empty name leaves suffix detection to the reader."""
    text = (value or "").strip().lower()
    if not text:
        return ""
    extension = text if text.startswith(".") else f".{text}"
    return TABLE_FORMAT_ALIASES.get(extension, extension)
