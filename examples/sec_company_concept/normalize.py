"""Normalize a locally saved SEC Company Concept response. No network access."""

import argparse
import json
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from typing import Any

MAX_IMPORT_BYTES = 16 * 1024 * 1024  # Match the native file-source limit.


def _cik(value: object) -> str:
    if type(value) not in (str, int) or not re.fullmatch(r"[0-9]{1,10}", str(value)):
        raise ValueError("CIK must contain 1–10 digits")
    if int(str(value)) == 0:
        raise ValueError("CIK must be positive")
    return str(value).zfill(10)


def _date(value: object, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError(f"{field} must be a YYYY-MM-DD date")
    return date.fromisoformat(value).isoformat()


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    if type(value) not in (int, Decimal) or not Decimal(value).is_finite():
        raise ValueError("val must be a finite JSON number or null")
    return Decimal(value)


def _text(value: Decimal | None) -> str | None:
    # Native JSON import retains strings verbatim instead of rounding as a float.
    return None if value is None else str(value)


def _invalid_number(value: str) -> None:
    raise ValueError(f"Invalid JSON number: {value}")


def observations(
    payload: object, *, cik: str, taxonomy: str, tag: str, unit: str,
) -> list[dict[str, Any]]:
    scope = {"cik": _cik(cik), "taxonomy": taxonomy, "tag": tag, "unit": unit}
    if (
        not isinstance(payload, dict)
        or _cik(payload.get("cik")) != scope["cik"]
        or payload.get("taxonomy") != taxonomy
        or payload.get("tag") != tag
    ):
        raise ValueError("Response company or concept differs from the requested scope")
    units = payload.get("units")
    facts = units.get(unit) if isinstance(units, dict) else None
    if not isinstance(facts, list) or not facts:
        raise ValueError(f"No observations for selected unit {unit!r}")

    periods: dict[tuple[str, str], list[tuple[str, str, str, Decimal | None]]] = defaultdict(list)
    for fact in facts:
        if not isinstance(fact, dict):
            raise ValueError("Each observation must be an object")
        start = "" if fact.get("start") is None else _date(fact["start"], "start")
        end, filed = _date(fact.get("end"), "end"), _date(fact.get("filed"), "filed")
        if start and start > end:
            raise ValueError(f"Period starts after its end: {start} to {end}")
        form, accn = fact.get("form"), fact.get("accn")
        if not isinstance(form, str) or not form.strip():
            raise ValueError("Each observation requires a filing form")
        if not isinstance(accn, str) or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accn):
            raise ValueError("Each observation requires a filing accession (accn)")
        periods[(start, end)].append((filed, accn, form, _decimal(fact.get("val"))))

    rows: list[dict[str, Any]] = []
    for (start, end), filings in sorted(periods.items()):
        filings.sort(key=lambda item: (*item[:3], _text(item[3]) or ""))
        original = previous = None
        original_filed, previous_filed = filings[0][0], None
        for filed, items in groupby(filings, key=lambda item: item[0]):
            day = list(items)
            known = [value for _, _, _, value in day if value is not None]
            if len(set(known)) > 1:
                raise ValueError(f"Conflicting same-day values for {start or '(instant)'} to {end} on {filed}")
            if filed == original_filed and len(known) == len(day):
                original = known[0]
            changed = bool(known and previous is not None and known[0] != previous)
            for _, accn, form, value in day:
                candidate = changed and value is not None
                rows.append({
                    **scope,
                    "start": start or None,
                    "end": end,
                    "filed": filed,
                    "form": form,
                    "accn": accn,
                    "original_filed": original_filed,
                    "original_value": _text(original),
                    "reported_value": _text(value),
                    "previous_known_filed": previous_filed,
                    "previous_known_value": _text(previous),
                    "restatement_candidate_value": _text(value) if candidate else None,
                })
            if known:
                previous, previous_filed = known[0], filed
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Saved Company Concept response")
    parser.add_argument("output", type=Path, help="New normalized JSON file (will not overwrite)")
    for field in ("cik", "taxonomy", "tag", "unit"):
        parser.add_argument(f"--{field}", required=True)
    args = parser.parse_args()
    try:
        with args.input.open("rb") as stream:
            raw = stream.read(MAX_IMPORT_BYTES + 1)
        if len(raw) > MAX_IMPORT_BYTES:
            raise ValueError("Input is larger than 16 MiB")
        payload = json.loads(raw, parse_float=Decimal, parse_constant=_invalid_number)
        rows = observations(payload, cik=args.cik, taxonomy=args.taxonomy, tag=args.tag, unit=args.unit)
        output = json.dumps({"observations": rows}, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        if len(output) > MAX_IMPORT_BYTES:
            raise ValueError("Normalized JSON exceeds the native 16 MiB import limit")
        with args.output.open("xb") as stream:
            stream.write(output)
    except (OSError, ArithmeticError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"Wrote {len(rows)} observations to {args.output}")


if __name__ == "__main__":
    main()
