"""Local EU TED UBL 2.3 eForms ContractNotice profile for tender review."""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from io import BytesIO
from typing import Any
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

from .french_tenders import _DEADLINE, _ID, _pick

_ROOT = "{urn:oasis:names:specification:ubl:schema:xsd:ContractNotice-2}ContractNotice"
_B = "{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}"
_A = "{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}"
_X = "{urn:oasis:names:specification:ubl:schema:xsd:CommonExtensionComponents-2}"
_EXT = "{http://data.europa.eu/p27/eforms-ubl-extensions/1}"
_AC = "{http://data.europa.eu/p27/eforms-ubl-extension-aggregate-components/1}"
_BC = "{http://data.europa.eu/p27/eforms-ubl-extension-basic-components/1}"
_ZONE = r"(Z|[+-](?:0[0-9]|1[0-3]):[0-5][0-9]|[+-]14:00)"
_CUSTOMIZATIONS = ("eforms-sdk-1.13", "eforms-sdk-1.14")
_BAD = "TED 公告结构、身份或日期证据缺失、歧义或超出支持范围"
_CHANGES = "/ContractNotice/UBLExtensions/UBLExtension/ExtensionContent/EformsExtension/Changes"
_NON_LOT_SECTION = re.compile(r"[A-Z][A-Z0-9_-]{0,31}")
_LOT_SCOPE = re.compile(r"\blots?\b|n[°º]\s*[0-9]", re.I)
_DEADLINE_CHANGE = re.compile(
    r"(?:date limite|date de limite|remise des offres|r[ée]ception des offres|dlro)[^.]{0,160}"
    r"(?:modifi\w*|r[ée]port\w*|prolong\w*|d[ée]cal\w*|au lieu|lire|prorog\w*|nouvelle|changement)"
    r"|(?:modifi\w*|r[ée]port\w*|prolong\w*|d[ée]cal\w*|au lieu|lire|prorog\w*|nouvelle|changement)"
    r"[^.]{0,160}(?:date limite|date de limite|remise des offres|r[ée]ception des offres|dlro)", re.I)
_SOURCE_NOTICE = re.compile(r"/(?:[a-z]{2}/)?notice/([0-9]{6}-[0-9]{4})/xml$")


def _tree(data: bytes) -> Element:
    depth = count = 0
    try:
        events = SafeET.iterparse(BytesIO(data), events=("start", "end"), forbid_dtd=True,
                                  forbid_entities=True, forbid_external=True)
        for event, _ in events:
            if event == "start":
                depth += 1
                count += 1
                if depth > 64 or count > 20_000:
                    raise ValueError(_BAD)
            else:
                depth -= 1
    except (DefusedXmlException, ParseError, LookupError, UnicodeError) as exc:
        raise ValueError(_BAD) from exc
    root = events.root
    if root.tag != _ROOT:
        raise ValueError(_BAD)
    return root


def _children(node: Element, name: str) -> list[Element]:
    found = [x for x in node if x.tag.rsplit("}", 1)[-1] == name.rsplit("}", 1)[-1]]
    if any(x.tag != name for x in found):
        raise ValueError(_BAD)
    return found


def _one(node: Element, *names: str) -> Element:
    for name in names:
        found = _children(node, name)
        if len(found) != 1:
            raise ValueError(_BAD)
        node = found[0]
    return node


def _value(node: Element, name: str, **attrs: str) -> str:
    item = _one(node, name)
    text = (item.text or "").strip()
    if len(item) or not text or len(text) > 16_384 or any(item.get(k) != v for k, v in attrs.items()):
        raise ValueError(_BAD)
    return text


def _period(node: Element, path: str, *, opening: bool = False) -> dict[str, Any]:
    prefix = "Occurrence" if opening else "End"
    day = _value(node, _B + prefix + "Date")
    time = _value(node, _B + prefix + "Time")
    left = re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2})" + _ZONE, day)
    right = re.fullmatch(r"([0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.0{1,9})?)" + _ZONE, time)
    if not left or not right:
        raise ValueError(_BAD)
    offset = left[2].replace("Z", "+00:00")
    if offset == "-00:00" or offset != right[2].replace("Z", "+00:00"):
        raise ValueError(_BAD)
    try:
        wall = datetime.fromisoformat(left[1] + "T" + right[1])
    except ValueError as exc:
        raise ValueError(_BAD) from exc
    return {"wall_deadline": wall.isoformat(), "offset": offset, "raw_date": day, "raw_time": time,
            "raw": f"{wall:%d/%m/%Y %H:%M:%S} (UTC{offset})", "locator": path,
            "date_locator": path + "/" + prefix + "Date", "time_locator": path + "/" + prefix + "Time"}


def _stable_text(project: Element) -> tuple[str, str]:
    name = _value(project, _B + "Name", languageID="FRA")
    descriptions = _children(project, _B + "Description")
    description = (_value(project, _B + "Description", languageID="FRA") if descriptions else "")
    # Lot Notes are free-form procurement text and may legitimately change in a correction.
    return name, hashlib.sha256((name + "\0" + description).encode()).hexdigest()


def _lots(notice: Element, selector: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    nodes = _children(notice, _A + "ProcurementProjectLot")
    if not 2 <= len(nodes) <= 512:
        raise ValueError(_BAD)
    lots: dict[str, Any] = {}
    contrasts: list[dict[str, Any]] = []
    names: set[str] = set()
    internal_ids: set[str] = set()
    for i, node in enumerate(nodes, 1):
        path = "/ContractNotice/ProcurementProjectLot[" + str(i) + "]"
        key = _value(node, _B + "ID", schemeName="Lot")
        project = _one(node, _A + "ProcurementProject")
        title, identity = _stable_text(project)
        internal = _value(project, _B + "ID") if _children(project, _B + "ID") else None
        if (key in lots or not re.fullmatch("LOT-[0-9]{4}", key)
                or (internal is not None and internal in internal_ids)
                or (internal is None and identity in names)
                or (internal is not None and (not 1 <= len(internal) <= 128
                                              or any(ord(char) < 32 or char in "<>" for char in internal)))):
            raise ValueError(_BAD)
        names.add(identity)
        if internal is not None:
            internal_ids.add(internal)
        process = _one(node, _A + "TenderingProcess")
        base = path + "/TenderingProcess/"
        deadline = "TenderSubmissionDeadlinePeriod"
        selected = _period(_one(process, _A + deadline), base + deadline)
        choices = [(_DEADLINE, selected["raw"], selected["locator"])]
        present: dict[str, bool] = {}
        for field, text, flag in (
            ("AdditionalInformationRequestPeriod", "Date limite de demande d’informations complémentaires", "questions_present"),
            ("OpenTenderEvent", "Date d’ouverture des plis", "opening_present"),
        ):
            present[flag] = bool(_children(process, _A + field))
            if not present[flag]:
                continue
            opening = field == "OpenTenderEvent"
            other = _period(_one(process, _A + field), base + field, opening=opening)
            if (other["offset"] != selected["offset"]
                    or (opening and other["wall_deadline"] < selected["wall_deadline"])
                    or (not opening and other["wall_deadline"] > selected["wall_deadline"])):
                raise ValueError(_BAD)
            choices.append((text, other["raw"], other["locator"]))
            contrasts.append({**other, "lot": key, "label": text, "selected_locator": selected["locator"]})
        if len(choices) == 1 and selector == "time":
            raise ValueError(_BAD)
        _pick(choices, selector)
        lots[key] = {**selected, **present, "lot_locator": path + "/ID", "lot_context": identity,
                     "title_sha256": hashlib.sha256(title.encode()).hexdigest(),
                     "internal_sha256": (hashlib.sha256(internal.encode()).hexdigest()
                                         if internal is not None else None),
                     "title_locator": path + "/ProcurementProject/Name", "internal_id": internal,
                     "internal_locator": path + "/ProcurementProject/ID" if internal is not None else None}
    return lots, contrasts


def _claims(changes: Element, reason: Element | None, lots: dict[str, Any]) -> list[dict[str, Any]]:
    if reason is not None:
        codes = _children(reason, _B + "ReasonCode")
        if len(codes) != 1 or codes[0].get("listName") != "change-corrig-justification":
            raise ValueError(_BAD)
    nodes = _children(changes, _AC + "Change")
    if not 1 <= len(nodes) <= 512:
        raise ValueError(_BAD)
    reason_text = (" ".join(_value(reason, _BC + "ReasonDescription", languageID="FRA").split())
                   if reason is not None and _children(reason, _BC + "ReasonDescription") else "")
    claims: list[dict[str, Any]] = []
    for index, change in enumerate(nodes, 1):
        sections = _children(change, _AC + "ChangedSection")
        if not 1 <= len(sections) <= 32:
            raise ValueError(_BAD)
        keys = []
        for section in sections:
            key = _value(section, _BC + "ChangedSectionIdentifier")
            keys.append(key)
        found = _children(change, _BC + "ChangeDescription")
        if len(found) > 1:
            raise ValueError(_BAD)
        text = " ".join(_value(change, _BC + "ChangeDescription", languageID="FRA").split()) if found else ""
        has_description = bool(text)
        text = text or reason_text
        path = _CHANGES + "/Change[" + str(index) + "]"
        deadline_change = has_description and _DEADLINE_CHANGE.search(text) is not None
        if len(keys) == 1:
            key = keys[0]
            if key in lots:
                claims.append({"declared_lots": [key], "text": text, "deadline_claim": deadline_change,
                               "locator": path + "/ChangeDescription",
                               "section_locator": path + "/ChangedSection/ChangedSectionIdentifier",
                               "scope_locators": [lots[key]["locator"]]})
            elif not _NON_LOT_SECTION.fullmatch(key) or key.startswith("LOT-"):
                raise ValueError(_BAD)
            elif deadline_change:
                claims.append({"declared_lots": sorted(lots), "text": text,
                               "locator": path + "/ChangeDescription",
                               "section_locator": path + "/ChangedSection/ChangedSectionIdentifier",
                               "scope_locators": [lots[k]["locator"] for k in sorted(lots)]})
            else:
                claims.append({"declared_lots": [], "non_lot_scope": True, "text": text,
                               "locator": path + "/ChangeDescription",
                               "section_locator": path + "/ChangedSection/ChangedSectionIdentifier",
                               "scope_locators": []})
        else:
            if any(key not in lots and (not _NON_LOT_SECTION.fullmatch(key) or key.startswith("LOT-"))
                   for key in keys) or (deadline_change and _LOT_SCOPE.search(text)):
                raise ValueError(_BAD)
            claims.append({"declared_lots": [], "non_lot_scope": True, "deadline_claim": deadline_change,
                           "text": text, "locator": path + "/ChangeDescription",
                           "section_locator": path + "/ChangedSection",
                           "scope_identifiers": keys,
                           "scope_locators": [lots[key]["locator"] for key in keys if key in lots]})
    return claims


def parse_ted_notice(data: bytes, selector: str, source: str) -> dict[str, Any]:
    """Read one official TED UBL ContractNotice without fetching or interpreting HTML."""
    parsed = urlsplit(source)
    match = _SOURCE_NOTICE.search(parsed.path)
    if (parsed.scheme != "https" or (parsed.hostname or "").lower() != "ted.europa.eu"
            or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment or not match):
        raise ValueError(_BAD)
    root = _tree(data)
    if (_value(root, _B + "UBLVersionID") != "2.3"
            or _value(root, _B + "CustomizationID") not in _CUSTOMIZATIONS
            or _value(root, _B + "NoticeLanguageCode") != "FRA"):
        raise ValueError(_BAD)
    notice_id = _value(root, _B + "ID", schemeName="notice-id").lower()
    procedure = _value(root, _B + "ContractFolderID").lower()
    version = _value(root, _B + "VersionID")
    if (not re.fullmatch(_ID, notice_id) or not re.fullmatch(_ID, procedure)
            or not re.fullmatch(r"[0-9]{2}", version)):
        raise ValueError(_BAD)
    extension = _one(root, _X + "UBLExtensions", _X + "UBLExtension", _X + "ExtensionContent",
                     _EXT + "EformsExtension")
    publication = _one(extension, _AC + "Publication")
    publication_id = _value(publication, _BC + "NoticePublicationID")
    pub_match = re.fullmatch(r"0*([0-9]{6}-[0-9]{4})", publication_id)
    if not pub_match or pub_match.group(1) != match.group(1):
        raise ValueError(_BAD)
    publication_date = _value(publication, _BC + "PublicationDate")
    pub_day = re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2})" + _ZONE, publication_date)
    if not pub_day:
        raise ValueError(_BAD)
    try:
        date.fromisoformat(pub_day.group(1))
    except ValueError as exc:
        raise ValueError(_BAD) from exc
    lots, contrasts = _lots(root, selector)
    project = _one(root, _A + "ProcurementProject")
    _, project_context = _stable_text(project)
    project_ids = _children(project, _B + "ID")
    if project_ids:
        project_id = _value(project, _B + "ID")
        if not re.fullmatch(r"[A-Za-z0-9._ /-]{1,96}", project_id):
            raise ValueError(_BAD)
        technical_context = hashlib.sha256((project_id + "\0" + project_context).encode()).hexdigest()
    else:
        technical_context = hashlib.sha256(project_context.encode()).hexdigest()
    result: dict[str, Any] = {
        "procedure": procedure, "revision": notice_id + "-" + version,
        "publication_number": match.group(1), "published": pub_day.group(1),
        "notice_id": notice_id, "version_id": version, "source_format": "ted_eforms",
        "lots": lots, "contrasts": contrasts, "claims": [],
        "technical_context": technical_context,
        "locations": {"procedure": "/ContractNotice/ContractFolderID", "revision": "/ContractNotice/ID",
                       "version": "/ContractNotice/VersionID", "published": "/ContractNotice/UBLExtensions/UBLExtension/ExtensionContent/EformsExtension/Publication/PublicationDate"},
    }
    change_nodes = _children(extension, _AC + "Changes")
    if change_nodes:
        changes = _one(extension, _AC + "Changes")
        parent = _value(changes, _BC + "ChangedNoticeIdentifier").lower()
        if (not (re.fullmatch(r"[0-9]{6}-[0-9]{4}", parent)
                 or re.fullmatch(_ID + "-[0-9]{2}", parent))
                or parent in {match.group(1), notice_id + "-" + version}):
            raise ValueError(_BAD)
        reasons = _children(changes, _AC + "ChangeReason")
        if len(reasons) > 1:
            raise ValueError(_BAD)
        result.update(parent=parent, claims=_claims(changes, reasons[0] if reasons else None, lots))
    return result
