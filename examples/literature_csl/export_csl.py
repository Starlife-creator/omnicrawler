"""Convert saved OmniCrawler literature records. No network or third-party dependencies."""
from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any


def nonempty(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field}: expected non-empty text")
    return value.strip()


def normalize_doi(value: Any) -> str:
    value = nonempty(value, "doi")
    value = re.sub(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", "", value, flags=re.I)
    if not re.fullmatch(r"10\.\d{4,9}/\S+", value):
        raise ValueError("doi: unsupported identifier; correct it before merging")
    return value.lower()


def authors(value: Any) -> list[dict[str, str]]:
    # A free-form author string may contain commas within personal names.
    if isinstance(value, str):
        return [{"literal": nonempty(value, "authors")}]
    if not isinstance(value, list) or not value:
        raise ValueError("authors: expected text or a non-empty list")
    result = []
    for author in value:
        if isinstance(author, str):
            result.append({"literal": nonempty(author, "authors")})
        elif isinstance(author, dict) and set(author) in (
            {"literal"}, {"family"}, {"given", "family"},
        ):
            result.append({k: nonempty(author[k], k) for k in sorted(author)})
        else:
            raise ValueError("authors: expected literal or family/given names")
    return result


def metadata(data: dict) -> dict:
    fields: dict[str, Any] = {"title": nonempty(data.get("title"), "title")}
    for key, target in (("doi", "DOI"), ("journal", "container-title"),
                        ("year", "issued"), ("authors", "author")):
        value = data.get(key)
        if value is None or value == "" or (key == "authors" and value == []):
            continue
        if key == "doi":
            fields[target] = normalize_doi(value)
        elif key == "authors":
            fields[target] = authors(value)
        elif key == "year":
            if not re.fullmatch(r"[1-9][0-9]{3}", str(value).strip()):
                raise ValueError("year: expected a four-digit publication year")
            fields[target] = {"date-parts": [[int(value)]]}
        else:
            fields[target] = nonempty(value, key)
    return fields


def convert(records: Iterable[dict]) -> tuple[list[dict], dict]:
    groups: dict[str, list] = defaultdict(list)
    seen: set[str] = set()
    for index, row in enumerate(records, 1):
        if not isinstance(row, dict) or not isinstance(row.get("data"), dict):
            raise ValueError(f"record {index}: expected an OmniCrawler record with data")
        rid = nonempty(row.get("record_id"), "record_id")
        if rid in seen:
            raise ValueError(f"duplicate input record_id: {rid}")
        seen.add(rid)
        try:
            fields = metadata(row["data"])
        except ValueError as exc:
            raise ValueError(f"record {rid}: {exc}") from exc
        key = "doi:" + fields["DOI"] if "DOI" in fields else "record:" + rid
        groups[key].append((rid, fields))

    items, conflicts, provenance = [], [], {}
    for key, members in sorted(groups.items()):
        members.sort(key=lambda pair: pair[0])
        provenance[key] = [rid for rid, _ in members]
        item = {"id": key}
        for field in sorted({f for _, fields in members for f in fields}):
            candidates = [
                {"record_id": rid, "value": fields[field]}
                for rid, fields in members if field in fields
            ]
            item[field] = candidates[0]["value"]
            if any(c["value"] != item[field] for c in candidates):
                conflicts.append({"id": key, "field": field,
                                  "selected_record_id": candidates[0]["record_id"],
                                  "candidates": candidates})
        item["type"] = "article-journal" if "container-title" in item else "article"
        items.append(item)
    return items, {"input_count": len(seen), "output_count": len(items),
                   "sources": provenance, "conflicts": conflicts}


def read_records(path: Path) -> Iterable[dict]:
    with path.open(encoding="utf-8-sig") as handle:
        for lineno, line in enumerate(handle, 1):
            if line.strip():
                try:
                    yield json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"line {lineno}: invalid JSON") from exc


def export_file(source: Path, destination: Path) -> None:
    items, report = convert(read_records(source))
    # Only create a new directory after validating the entire input.
    destination.mkdir(exist_ok=False)
    for name, document in (("references.csl.json", items), ("conflicts.json", report)):
        with (destination / name).open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(document, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="existing records.jsonl")
    parser.add_argument("destination", type=Path, help="new output directory")
    args = parser.parse_args()
    try:
        export_file(args.source, args.destination)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Export failed: {exc}\n")


if __name__ == "__main__":
    main()
