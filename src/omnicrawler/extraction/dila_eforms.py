"""Local DILA BOAMP 3.2.5 ContractNotice profile; never interpret embedded HTML."""
from __future__ import annotations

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
_ZONE = r"([+-](?:0[0-9]|1[0-3]):[0-5][0-9]|[+-]14:00)"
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


def _period(node: Element, path: str) -> dict[str, str]:
    day, time = _value(node, _B + "EndDate"), _value(node, _B + "EndTime")
    left = re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2})" + _ZONE, day)
    right = re.fullmatch(r"([0-9]{2}:[0-9]{2}:[0-9]{2})" + _ZONE, time)
    if not left or not right or left[2] != right[2]:
        raise ValueError(_BAD)
    try:
        wall = datetime.fromisoformat(left[1] + "T" + right[1])
    except ValueError as exc:
        raise ValueError(_BAD) from exc
    return {"wall_deadline": wall.isoformat(), "offset": left[2], "raw_date": day, "raw_time": time,
            "raw": f"{wall:%d/%m/%Y %H:%M:%S} (UTC{left[2]})", "locator": path,
            "date_locator": path + "/EndDate", "time_locator": path + "/EndTime"}


def _lots(notice: Element, selector: str) -> tuple[dict[str, Any], dict[str, list[Row]], list[dict[str, str]]]:
    nodes = _children(notice, _A + "ProcurementProjectLot")
    if not 1 <= len(nodes) <= 512:
        raise ValueError(_BAD)
    lots: dict[str, Any] = {}
    titles: dict[str, list[Row]] = {}
    contrasts = []
    numbers: set[int] = set()
    for i, node in enumerate(nodes, 1):
        path = f"{_BASE}/ProcurementProjectLot[{i}]"
        key = _value(node, _B + "ID", schemeName="Lot")
        title = _value(_one(node, _A + "ProcurementProject"), _B + "Name", languageID="FRA")
        number = _LOT_NO.match(title)
        if not re.fullmatch("LOT-[0-9]{4}", key) or key in lots or not number or int(number[1]) in numbers:
            raise ValueError(_BAD)
        caption = title[number.end():].strip()
        if caption and not re.match(r":|[-–—]\s*[^\s0-9]", caption):
            raise ValueError(_BAD)
        if re.search(r"\b(?:lot\s+(?:n[°º]\s*)?|n[°º]\s*)[0-9]", caption, re.I):
            raise ValueError(_BAD)
        numbers.add(int(number[1]))
        titles[key] = [("Titre", title, path + "/ProcurementProject/Name")]
        process = _one(node, _A + "TenderingProcess")
        base = path + "/TenderingProcess/"
        deadline = "TenderSubmissionDeadlinePeriod"
        questions = "AdditionalInformationRequestPeriod"
        selected = _period(_one(process, _A + deadline), base + deadline)
        other = _period(_one(process, _A + questions), base + questions)
        label = "Date limite de demande d’informations complémentaires"
        # Apply the user's agreed rule to the same two competing fields, never to raw markup.
        _pick([(_DEADLINE, selected["raw"], selected["locator"]), (label, other["raw"], other["locator"])], selector)
        lots[key] = {**selected, "lot_locator": path + "/ID", "business_number": int(number[1])}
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
        if not match or match[2].lower() not in _MONTHS:
            raise ValueError(_BAD)
        month = _MONTHS.index(match[2].lower()) + 1
        wall = datetime(int(match[3]), month, int(match[1]), int(match[4]), int(match[5]))
        if any(lots[k]["wall_deadline"] != wall.isoformat() for k in claims[0]["declared_lots"]):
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
    archive = "https://echanges.dila.gouv.fr/OPENDATA/BOAMP/FluxHistorique/Boamp_v240/"
    if (not re.fullmatch(r"[0-9]{2}-[0-9]{1,8}", web) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", published)
            or source != archive + published.replace("-", "/") + "/" + web + ".xml"):
        raise ValueError(_BAD)
    date.fromisoformat(published)
    procedure = _value(notice, _B + "ContractFolderID").lower()
    revision = _value(notice, _B + "ID", schemeName="notice-id").lower() + "-" + _value(notice, _B + "VersionID")
    if not re.fullmatch(_ID, procedure) or not re.fullmatch(_ID + "-[0-9]{2}", revision):
        raise ValueError(_BAD)
    extension = _one(notice, _X + "UBLExtensions", _X + "UBLExtension", _X + "ExtensionContent", _EXT + "EformsExtension")
    lots, titles, contrasts = _lots(notice, selector)
    locations = {"procedure": _BASE + "/ContractFolderID", "revision": _BASE + "/ID",
                 "version": _BASE + "/VersionID", "idweb": _REF + "/IDWEB",
                 "published": "/ann/GESTION/INDEXATION/DATE_PUBLICATION"}
    result: dict[str, Any] = {"procedure": procedure, "revision": revision, "idweb": web, "published": published,
                              "locations": locations, "lots": lots, "contrasts": contrasts, "claims": []}
    if _children(extension, _AC + "Changes") or _children(ref, "ANNONCE_ANTERIEUR"):
        changes = _one(extension, _AC + "Changes")
        parent = _value(changes, _BC + "ChangedNoticeIdentifier").lower()
        previous = _value(_one(ref, "ANNONCE_ANTERIEUR"), "IDWEB")
        reason = _one(changes, _AC + "ChangeReason")
        if (len(changes) != 2 or len(reason) != 1 or _value(reason, _B + "ReasonCode") != "cor-buy"
                or not re.fullmatch(_ID + "-[0-9]{2}", parent) or not re.fullmatch("[0-9]{2}-[0-9]{1,8}", previous)):
            raise ValueError(_BAD)
        locations["parent"] = (_BASE + "/UBLExtensions/UBLExtension/ExtensionContent/EformsExtension/"
                               "Changes/ChangedNoticeIdentifier")
        locations["parent_idweb"] = _REF + "/ANNONCE_ANTERIEUR/IDWEB"
        note = _value(_one(notice, _A + "ProcurementProject"), _B + "Note", languageID="FRA")
        result.update(parent=parent, parent_idweb=previous, claims=_extension_claims(note, titles, lots))
    return result
