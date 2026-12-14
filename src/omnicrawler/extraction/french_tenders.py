"""Read French eForms text, keeping wall time and zone evidence separate."""
from __future__ import annotations

import html
import re
import unicodedata
from datetime import datetime
from typing import Any

from lxml import etree
from lxml import html as dom

_ID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_META = {"Identifiant de la procédure": "procedure", "Identifiant/version de l'avis": "revision",
         "Version de l'avis antérieur à modifier": "parent"}
_DEADLINE = "Date limite de réception des offres"
_DATE = re.compile(r"(\d{2}/\d{2}/\d{4}) (?:à )?(\d{2}:\d{2})(?::(\d{2}))?"
                   r"(?: \(UTC([+-])(\d{1,2})(?::([0-5]\d))?\)(?: .*)?)?")
_LINE = re.compile(r"(L[0-9]+(?:@P[0-9]+)?):\s*(.*)")
_CLAIM = re.compile(r"(?:réception|remise) des (?:offres|plis)", re.I)
_UPDATE = re.compile(r"report|repouss|modifi|prolong|au lieu|lire|rectifi|décal", re.I)
Row = tuple[str, str, str]


def _clock(raw: str) -> tuple[str, str]:
    match = _DATE.fullmatch(raw)
    if not match:
        raise ValueError("投标截止时间格式待复核")
    date, time, second, sign, hour, minute = match.groups()
    value = datetime.strptime(f"{date} {time}:{second or '00'}", "%d/%m/%Y %H:%M:%S")
    if not sign:
        return value.isoformat(), "unknown"
    if int(hour) * 60 + int(minute or 0) > 840:
        raise ValueError("UTC 偏移超出范围")
    return value.isoformat(), f"{sign}{int(hour):02d}:{minute or '00'}"


def _pick(rows: list[Row], selector: str) -> Row:
    """Rebuild the same escaped, date-only DOM used for teaching."""
    if not re.fullmatch(r"(?:time)?\.[a-z-]{1,96}|time", selector):
        raise ValueError("仅支持 time 或单一日期字段类名选择器")
    dates = [r for r in rows if re.match(r"^\d{2}/\d{2}/\d{4}(?:\s|$)", r[1])]
    if not dates or len(dates) > 128:
        raise ValueError("日期证据缺失或数量超限")
    parts = ['<div class="lot">']
    for label, raw, _ in dates:
        ascii_label = unicodedata.normalize("NFKD", label.lower()).encode("ascii", "ignore").decode()
        slug = "-".join(re.findall("[a-z]+", ascii_label)[-3:])
        kind = "has-offset" if re.search(r"\(UTC[+-]\d+", raw) else "local-clock"
        parts.append(f'<p class="{kind}">{html.escape(label)} : <time class="{slug}">{html.escape(raw)}</time></p>')
    root = dom.fromstring("".join(parts) + "</div>")
    chosen = root.cssselect(selector)
    if len(chosen) != 1 or chosen[0].tag != "time":
        raise ValueError("候选规则未唯一命中投标截止时间")
    row = dates[root.findall(".//time").index(chosen[0])]
    if row[0] != _DEADLINE or sum(r[0] == _DEADLINE for r in rows) != 1:
        raise ValueError("候选命中了其他日期或投标截止时间有歧义")
    return row


def _blocks(data: bytes) -> list[str]:
    """Render block boundaries without fetching assets or executing page code."""
    try:
        root = dom.document_fromstring(data.decode("utf-8-sig"), parser=dom.HTMLParser(no_network=True))
    except (etree.ParserError, etree.XMLSyntaxError) as exc:
        raise ValueError("公告 HTML 无法读取") from exc
    parts = []
    skip = 0
    boundaries = {"article", "section", "div", "br", "p", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6"}
    for event, node in etree.iterwalk(root, events=("start", "end")):
        if event == "start":
            if skip or node.tag in {"script", "style", "head", "template", "noscript"} or "hidden" in node.attrib:
                skip += 1
                continue
            if node.tag in boundaries:
                parts.append("\n")
            if node.text:
                parts.append(" ".join(node.text.split()))
        else:
            if skip:
                skip -= 1
            elif node.tag in boundaries:
                parts.append("\n")
            if not skip and node.tail:
                parts.append(" ".join(node.tail.split()))
    return [line.strip() for line in " ".join(parts).splitlines() if line.strip()]


def parse_notice(data: bytes, selector: str, *, html_source: bool = False) -> dict[str, Any]:
    """Parse one text-layer notice, optionally with indexed lines from a reader."""
    identity: dict[str, str] = {}
    locations: dict[str, str] = {}
    lots: dict[str, list[Row]] = {}
    headings: dict[str, str] = {}
    claims: list[dict[str, str]] = []
    lot = ""
    seen: set[str] = set()
    lines = _blocks(data) if html_source else data.decode("utf-8-sig").splitlines()
    for number, line in enumerate(lines, 1):
        if number > 50000 or len(line) > 16384:
            raise ValueError("公告文本行数或行长超限")
        indexed = None if html_source else _LINE.fullmatch(line)
        locator, content = indexed.groups() if indexed else (f"line/{number}", line)
        if html_source:
            locator = f"block/{number}"
        if locator in seen:
            raise ValueError("公告行号重复")
        seen.add(locator)
        label, colon, raw = " ".join(content.split()).partition(":")
        if "parent" in identity and _CLAIM.search(content) and _UPDATE.search(content):
            claims.append({"locator": locator, "text": content[:1024]})
        if not colon:
            continue
        label, raw = label.strip(), raw.strip()
        field = _META.get(label.replace("’", "'"))
        if field:
            token = raw.replace(" ", "").lower()
            if field in identity or not re.fullmatch(_ID + ("" if field == "procedure" else r"-\d{2}"), token):
                raise ValueError("公告身份或前件编号歧义")
            identity[field], locations[field] = token, locator
        elif label in {"Lot", "5.1 Identifiant technique du lot", "Identifiant technique du lot"}:
            if not re.fullmatch(r"LOT-\d{4}", raw) or raw in lots or len(lots) >= 512:
                raise ValueError("标段编号无效、重复或数量超限")
            lot = raw
            lots[lot] = []
            headings[lot] = locator
        elif label == _DEADLINE and not lot:
            raise ValueError("截止时间缺少标段")
        elif lot:
            lots[lot].append((label, raw, locator))
    if not {"procedure", "revision"} <= identity.keys() or not lots:
        raise ValueError("缺少项目、文号或标段证据")
    records = {}
    contrasts = []
    for key, rows in lots.items():
        _, raw, locator = _pick(rows, selector)
        clock, offset = _clock(raw)
        records[key] = {"wall_deadline": clock, "offset": offset, "raw": raw, "locator": locator,
                        "lot_locator": headings[key]}
        # Surface a competing deadline without treating it as a correction.
        for label, other, at in rows:
            if (at != locator and other != raw and _DATE.fullmatch(other)
                    and re.search(r"demande d[’']informations|ouverture|renseignements", label, re.I)):
                contrasts.append({"lot": key, "label": label, "raw": other, "locator": at,
                                  "selected_locator": locator})
                break
    return {**identity, "locations": locations, "lots": records, "claims": claims, "contrasts": contrasts}
