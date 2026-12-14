"""Local DILA BOAMP 3.2.5 ContractNotice profile; never interpret embedded HTML."""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from io import BytesIO
from typing import Any
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

from .french_tenders import _DEADLINE, _ID, _LOT_NO, Row, _deadline_claims, _pick

_ROOT = "{http://boamp.journal-officiel.gouv.fr/XML/3.2.5}ann"
_UBL = "urn:boamp:names:specification:ubl:schema:xsd:Common"
_B = "{" + _UBL + "BasicComponents-2}"
_A = "{" + _UBL + "AggregateComponents-2}"
_X = "{" + _UBL + "ExtensionComponents-2}"
_EXT = "{http://data.europa.eu/p27/eforms-ubl-extensions/1}"
_AC = "{http://data.europa.eu/p27/eforms-ubl-extension-aggregate-components/1}"
_BC = "{http://data.europa.eu/p27/eforms-ubl-extension-basic-components/1}"
_BASE = "/ann/DONNEES/EFORMS/ContractNotice"
_REF = "/ann/GESTION/REFERENCE"
_ZONE = r"(Z|[+-](?:0[0-9]|1[0-3]):[0-5][0-9]|[+-]14:00)"
_BAD = "DILA 公告结构、身份或日期证据缺失、歧义或超出支持范围"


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
    # A second occurrence using a different namespace is not a valid alternative.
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


def _period(node: Element, path: str, *, opening: bool = False) -> dict[str, str]:
    prefix = "Occurrence" if opening else "End"
    day = _value(node, _B + prefix + "Date")
    time = _value(node, _B + prefix + "Time")
    left = re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2})" + _ZONE, day)
    right = re.fullmatch(r"([0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.0{1,9})?" + _ZONE, time)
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


def _identity(project: Element, title: str, daily_project: str | None, seen: set[str]) -> dict[str, Any]:
    if daily_project is None:
        number = _LOT_NO.match(title)
        if not number:
            raise ValueError(_BAD)
        caption = title[number.end():].strip()
        if caption and not re.match(r":|[-–—]\s*[^\s0-9]", caption):
            raise ValueError(_BAD)
        if re.search(r"\b(?:lot\s+(?:n[°º]\s*)?|n[°º]\s*)[0-9]", caption, re.I):
            raise ValueError(_BAD)
        identity = str(int(number[1]))
        binding: dict[str, Any] = {"business_number": int(identity)}
    else:
        # Internal references are stability checks, not authority for a lot's business number.
        identity = _value(project, _B + "ID")
        if (not re.fullmatch(re.escape(daily_project) + r"[1-9][0-9]{0,3}", identity)
                or re.search(r"\b(?:lots?\s+(?:n[°º]\s*)?|n[°º]\s*)[0-9]", title, re.I)):
            raise ValueError(_BAD)
        binding = {"internal_sha256": hashlib.sha256(identity.encode()).hexdigest(),
                   "title_sha256": hashlib.sha256(title.encode()).hexdigest()}
    if identity in seen:
        raise ValueError(_BAD)
    seen.add(identity)
    return binding


def _lots(
    notice: Element, selector: str, daily_project: str | None,
) -> tuple[dict[str, Any], dict[str, list[Row]], list[dict[str, str]]]:
    nodes = _children(notice, _A + "ProcurementProjectLot")
    if not 1 <= len(nodes) <= 512:
        raise ValueError(_BAD)
    lots: dict[str, Any] = {}
    titles: dict[str, list[Row]] = {}
    contrasts = []
    seen: set[str] = set()
    for i, node in enumerate(nodes, 1):
        path = f"{_BASE}/ProcurementProjectLot[{i}]"
        key = _value(node, _B + "ID", schemeName="Lot")
        if not re.fullmatch("LOT-[0-9]{4}", key) or key in lots:
            raise ValueError(_BAD)
        project = _one(node, _A + "ProcurementProject")
        title = _value(project, _B + "Name", languageID="FRA")
        binding = _identity(project, title, daily_project, seen)
        titles[key] = [("Titre", title, path + "/ProcurementProject/Name")]
        process = _one(node, _A + "TenderingProcess")
        base = path + "/TenderingProcess/"
        deadline = "TenderSubmissionDeadlinePeriod"
        questions = "AdditionalInformationRequestPeriod"
        selected = _period(_one(process, _A + deadline), base + deadline)
        if daily_project is None:
            other = _period(_one(process, _A + questions), base + questions)
            label = "Date limite de demande d’informations complémentaires"
        else:
            if _children(process, _A + questions):
                raise ValueError(_BAD)
            other = _period(_one(process, _A + "OpenTenderEvent"), base + "OpenTenderEvent", opening=True)
            label = "Date d’ouverture des plis"
            if other["offset"] != selected["offset"] or other["wall_deadline"] <= selected["wall_deadline"]:
                raise ValueError(_BAD)
            binding["internal_locator"] = path + "/ProcurementProject/ID"
            binding["title_locator"] = path + "/ProcurementProject/Name"
        # Apply the user's agreed rule to the same two competing fields, never to raw markup.
        _pick([(_DEADLINE, selected["raw"], selected["locator"]), (label, other["raw"], other["locator"])], selector)
        lots[key] = {**selected, "lot_locator": path + "/ID", **binding}
        contrasts.append({**other, "lot": key, "label": label, "selected_locator": selected["locator"]})
    return lots, titles, contrasts


_SUBJECT = r"date limite de (?:remise|réception) des (?:offres|plis)"
_DELAY = re.compile(
    rf"Report de la {_SUBJECT} pour (?:le lot (?:n[°º]\s*)?[0-9]{{1,4}}(?: uniquement)?"
    r"|les lots [0-9]{1,4} et [0-9]{1,4}|tous les lots)[.]?", re.I,
)
_RESTATEMENT = re.compile(
    rf"La {_SUBJECT} est reportée au ([0-9]{{1,2}}) ([a-zéû]+) ([0-9]{{4}}), à ([0-9]{{1,2}}) h([0-9]{{2}})[.]?", re.I,
)
_MONTHS = "janvier février mars avril mai juin juillet août septembre octobre novembre décembre".split()


_CHANGE_PATH = _BASE + "/UBLExtensions/UBLExtension/ExtensionContent/EformsExtension/Changes"
_STAMP = r"([0-9]{1,2}) ([a-zéû]+) ([0-9]{4}) à ([0-9]{1,2})\s*h([0-9]{2})"
_SECTION = re.compile(
    r"La section 5 concernant le lot n[°º]\s*([1-9][0-9]{0,3}) est modifiée\. "
    rf"La {_SUBJECT} est prolongée au {_STAMP}\. "
    rf"La date d['’]ouverture des plis est également prolongée au {_STAMP}\. "
    rf"Pour les autres lots, la {_SUBJECT} reste inchangée\.", re.I,
)
_REASON = re.compile(
    r"[AÀ] la suite de la modification des pièces du DCE concernant uniquement le lot n[°º]\s*([1-9][0-9]{0,3}), "
    rf"il est nécessaire de décaler la {_SUBJECT} uniquement pour ce lot\.", re.I,
)


def _wall(parts: tuple[str, ...]) -> str:
    day, month, year, hour, minute = parts
    if month.lower() not in _MONTHS:
        raise ValueError(_BAD)
    return datetime(int(year), _MONTHS.index(month.lower()) + 1, int(day), int(hour), int(minute)).isoformat()


def _daily_claim(
    project: str, changes: Element, reason: Element, lots: dict[str, Any], contrasts: list[dict[str, str]],
) -> dict[str, Any]:
    change = _one(changes, _AC + "Change")
    section = _one(change, _AC + "ChangedSection")
    key = _value(section, _BC + "ChangedSectionIdentifier")
    if (len(changes) != 3 or len(change) != 2 or len(section) != 1 or len(reason) != 2 or key not in lots
            or _one(reason, _B + "ReasonCode").get("listName") != "change-corrig-justification"):
        raise ValueError(_BAD)
    text = " ".join(_value(change, _BC + "ChangeDescription", languageID="FRA").split())
    why = " ".join(_value(reason, _BC + "ReasonDescription", languageID="FRA").split())
    statement, explanation = _SECTION.fullmatch(text), _REASON.fullmatch(why)
    if not statement or not explanation or statement[1] != explanation[1]:
        raise ValueError(_BAD)
    # The explicit section selects the lot. A coincidentally matching suffix or clock never selects it.
    check = hashlib.sha256((project + statement[1]).encode()).hexdigest()
    opening = next(row for row in contrasts if row["lot"] == key)
    if (lots[key]["internal_sha256"] != check or _wall(statement.groups()[1:6]) != lots[key]["wall_deadline"]
            or _wall(statement.groups()[6:]) != opening["wall_deadline"]):
        raise ValueError(_BAD)
    return {"declared_lots": [key], "declared_number": int(statement[1]), "text": text,
            "section_locator": _CHANGE_PATH + "/Change/ChangedSection/ChangedSectionIdentifier",
            "locator": _CHANGE_PATH + "/Change/ChangeDescription",
            "scope_locators": [_CHANGE_PATH + "/ChangeReason/ReasonDescription",
                               _BASE + "/ProcurementProject/ID", lots[key]["internal_locator"], opening["locator"]]}


def _stable_text(project: Element) -> tuple[str, str]:
    name = _value(project, _B + "Name", languageID="FRA")
    description = _value(project, _B + "Description", languageID="FRA")
    if _children(project, _B + "Note"):
        note = " ".join(_value(project, _B + "Note", languageID="FRA").split())
        if re.search(r"\b(?:date limite|report\w*|annul\w*|décal\w*|prolong\w*|échéance|ouverture)\b", note, re.I):
            raise ValueError(_BAD)
    return name, hashlib.sha256((name + "\0" + description).encode()).hexdigest()


def _technical_lots(
    nodes: list[Element], selector: str,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    if not 2 <= len(nodes) <= 512:
        raise ValueError(_BAD)
    lots: dict[str, Any] = {}
    contrasts = []
    names: set[str] = set()
    for i, node in enumerate(nodes, 1):
        path = f"{_BASE}/ProcurementProjectLot[{i}]"
        key = _value(node, _B + "ID", schemeName="Lot")
        project = _one(node, _A + "ProcurementProject")
        title, identity = _stable_text(project)
        internal = _value(project, _B + "ID") if _children(project, _B + "ID") else None
        label = " ".join(title.casefold().split())
        if (key in lots or not re.fullmatch("LOT-[0-9]{4}", key) or label in names or label[0].isdigit()
                or re.search(r"\b(?:lots?\s+(?:n[°º]\s*)?|n[°º]\s*)[0-9]", title, re.I)
                or (internal is not None and not re.fullmatch(r"[1-9][0-9]{0,3}", internal))):
            raise ValueError(_BAD)
        names.add(label)
        process = _one(node, _A + "TenderingProcess")
        base = path + "/TenderingProcess/"
        deadline = "TenderSubmissionDeadlinePeriod"
        selected = _period(_one(process, _A + deadline), base + deadline)
        choices = [(_DEADLINE, selected["raw"], selected["locator"])]
        present = {}
        fields = [
            ("AdditionalInformationRequestPeriod", "Date limite de demande d’informations complémentaires",
             "questions_present"),
            ("OpenTenderEvent", "Date d’ouverture des plis", "opening_present"),
        ]
        for field, text, flag in fields:
            present[flag] = bool(_children(process, _A + field))
            if not present[flag]:
                continue
            opening = field == "OpenTenderEvent"
            other = _period(_one(process, _A + field), base + field, opening=opening)
            if (other["offset"] != selected["offset"]
                    or (opening and other["wall_deadline"] <= selected["wall_deadline"])
                    or (not opening and other["wall_deadline"] > selected["wall_deadline"])):
                raise ValueError(_BAD)
            choices.append((text, other["raw"], other["locator"]))
            contrasts.append({**other, "lot": key, "label": text, "selected_locator": selected["locator"]})
        if len(choices) == 1 and selector == "time":
            raise ValueError(_BAD)
        _pick(choices, selector)
        lots[key] = {**selected, **present, "lot_locator": path + "/ID", "lot_context": identity,
                     "title_locator": path + "/ProcurementProject/Name", "internal_id": internal,
                     "internal_locator": path + "/ProcurementProject/ID" if internal is not None else None}
    return lots, contrasts


def _whole_claim(changes: Element, reason: Element, lots: dict[str, Any]) -> dict[str, Any]:
    """BT-762 is context, not BT-141. Require a single all-section change AND a verified delay for every lot."""
    change = _one(changes, _AC + "Change")
    sections = _children(change, _AC + "ChangedSection")
    text = " ".join(_value(reason, _BC + "ReasonDescription", languageID="FRA").split())
    if (len(changes) != 3 or len(reason) != 2 or len(sections) != len(change) or len(sections) != len(lots)
            or _one(reason, _B + "ReasonCode").get("listName") != "change-corrig-justification"
            or not re.fullmatch(rf"Report (?:de la )?{_SUBJECT}\.?", text, re.I)):
        raise ValueError(_BAD)
    locators = {}
    for i, section in enumerate(sections, 1):
        key = _value(section, _BC + "ChangedSectionIdentifier")
        if len(section) != 1 or key in locators or key not in lots:
            raise ValueError(_BAD)
        locators[key] = _CHANGE_PATH + f"/Change/ChangedSection[{i}]/ChangedSectionIdentifier"
    return {"locator": _CHANGE_PATH + "/ChangeReason/ReasonDescription", "text": text,
            "basis": "BT-762 + all BT-13716 + per-lot BT-131", "declared_lots": sorted(locators),
            "scope_locators": [locators[k] for k in sorted(locators)]}


def _extension_claims(note: str, titles: dict[str, list[Row]], lots: dict[str, Any]) -> list[dict[str, Any]]:
    # Only a direct affirmative instruction in the main project note is supported.
    text = " ".join(note.split())
    row = (_BASE + "/ProcurementProject/Note", "Informations complémentaires : " + text)
    claims = _deadline_claims([row], titles)
    if (len(claims) != 1 or not claims[0].get("declared_lots") or claims[0].get("scope_unresolved")
            or not _DELAY.fullmatch(claims[0]["text"]) or not text.startswith(claims[0]["text"])):
        raise ValueError(_BAD)
    extra = text[len(claims[0]["text"]):].strip()
    if re.search(r"\b(?:annul\w*|retrait|retir\w*|révoqu\w*|renonc\w*|sans effet|sauf|except\w*)\b", extra, re.I):
        raise ValueError(_BAD)
    # The optional repeated clock is a cross-check, never a substitute for the per-lot fields.
    for sentence in re.split(r"(?<=[.;])\s+", extra):
        if not re.search(r"\b(?:date limite|report\w*|échéance)\b", sentence, re.I):
            continue
        match = _RESTATEMENT.fullmatch(sentence)
        if not match:
            raise ValueError(_BAD)
        wall = _wall(match.groups())
        if any(lots[k]["wall_deadline"] != wall for k in claims[0]["declared_lots"]):
            raise ValueError(_BAD)
    return claims


def parse_dila_notice(data: bytes, selector: str, source: str) -> dict[str, Any]:
    root = _tree(data)
    body = _one(root, "DONNEES")
    envelope = _one(body, "EFORMS")
    notice = _one(envelope, "ContractNotice")
    if (len(body) != 1 or len(envelope) != 1 or _value(notice, _B + "UBLVersionID") != "2.3"
            or _value(notice, _B + "CustomizationID") != "eforms-sdk-1.13"
            or _value(notice, _B + "NoticeLanguageCode") != "FRA"):
        raise ValueError(_BAD)
    management = _one(root, "GESTION")
    ref = _one(management, "REFERENCE")
    web = _value(ref, "IDWEB")
    published = _value(_one(management, "INDEXATION"), "DATE_PUBLICATION")
    archive = "https://echanges.dila.gouv.fr/OPENDATA/BOAMP/"
    suffix = published.replace("-", "/") + "/" + web + ".xml"
    daily_url = archive + suffix
    if (not re.fullmatch(r"[0-9]{2}-[0-9]{1,8}", web) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", published)
            or source not in (archive + "FluxHistorique/Boamp_v240/" + suffix, daily_url)):
        raise ValueError(_BAD)
    date.fromisoformat(published)
    procedure = _value(notice, _B + "ContractFolderID").lower()
    revision = _value(notice, _B + "ID", schemeName="notice-id").lower() + "-" + _value(notice, _B + "VersionID")
    if not re.fullmatch(_ID, procedure) or not re.fullmatch(_ID + "-[0-9]{2}", revision):
        raise ValueError(_BAD)
    extension = _one(notice, _X + "UBLExtensions", _X + "UBLExtension", _X + "ExtensionContent", _EXT + "EformsExtension")
    daily_project = None
    if source == daily_url:
        project = _one(notice, _A + "ProcurementProject")
        daily_project = _value(project, _B + "ID")
        note = " ".join(_value(project, _B + "Note", languageID="FRA").split())
        sensitive = r"\b(?:date limite|report\w*|décal\w*|annul\w*|prolong\w*|ouverture|échéance)\b"
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,96}", daily_project) or re.search(sensitive, note, re.I):
            raise ValueError(_BAD)
    nodes = _children(notice, _A + "ProcurementProjectLot")
    if not 1 <= len(nodes) <= 512:
        raise ValueError(_BAD)
    technical = daily_project is None and all(
        not _LOT_NO.match(_value(_one(lot, _A + "ProcurementProject"), _B + "Name", languageID="FRA")) for lot in nodes
    )
    titles: dict[str, list[Row]] = {}
    if technical:
        project = _one(notice, _A + "ProcurementProject")
        if _children(project, _B + "Note"):
            raise ValueError(_BAD)
        project_id = _value(project, _B + "ID")
        _, context = _stable_text(project)
        lots, contrasts = _technical_lots(nodes, selector)
    else:
        lots, titles, contrasts = _lots(notice, selector, daily_project)
    locations = {"procedure": _BASE + "/ContractFolderID", "revision": _BASE + "/ID",
                 "version": _BASE + "/VersionID", "idweb": _REF + "/IDWEB",
                 "published": "/ann/GESTION/INDEXATION/DATE_PUBLICATION"}
    result: dict[str, Any] = {"procedure": procedure, "revision": revision, "idweb": web, "published": published,
                              "locations": locations, "lots": lots, "contrasts": contrasts, "claims": []}
    if daily_project is not None:
        result["daily_context"] = hashlib.sha256((daily_project + "\0" + note).encode()).hexdigest()
    if technical:
        result["technical_context"] = hashlib.sha256((project_id + "\0" + context).encode()).hexdigest()
    if _children(extension, _AC + "Changes") or _children(ref, "ANNONCE_ANTERIEUR"):
        changes = _one(extension, _AC + "Changes")
        parent = _value(changes, _BC + "ChangedNoticeIdentifier").lower()
        previous = _value(_one(ref, "ANNONCE_ANTERIEUR"), "IDWEB")
        reason = _one(changes, _AC + "ChangeReason")
        if (_value(reason, _B + "ReasonCode") != "cor-buy"
                or not re.fullmatch(_ID + "-[0-9]{2}", parent) or not re.fullmatch("[0-9]{2}-[0-9]{1,8}", previous)):
            raise ValueError(_BAD)
        locations["parent"] = _CHANGE_PATH + "/ChangedNoticeIdentifier"
        locations["parent_idweb"] = _REF + "/ANNONCE_ANTERIEUR/IDWEB"
        if technical:
            claims = [_whole_claim(changes, reason, lots)]
        elif daily_project is not None:
            claims = [_daily_claim(daily_project, changes, reason, lots, contrasts)]
        else:
            if len(changes) != 2 or len(reason) != 1:
                raise ValueError(_BAD)
            note = _value(_one(notice, _A + "ProcurementProject"), _B + "Note", languageID="FRA")
            claims = _extension_claims(note, titles, lots)
        result.update(parent=parent, parent_idweb=previous, claims=claims)
    return result
