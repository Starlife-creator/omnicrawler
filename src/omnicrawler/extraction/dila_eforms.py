"""Local DILA BOAMP 3.2.5 ContractNotice profile; never interpret embedded HTML."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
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
_CUSTOMIZATIONS = ("eforms-sdk-1.13", "eforms-sdk-1.14")


class DilaFormatGateError(ValueError):
    """A recognized, readable archive failed a specifically identified format prerequisite."""

    def __init__(self, gate: str, detail: str) -> None:
        super().__init__(detail)
        self.gate = gate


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


def _identity(project: Element, title: str, daily_project: str | None, seen: set[str], key: str) -> dict[str, Any]:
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
        expected_number = int(key.rsplit("-", 1)[1])
        for mention in re.finditer(r"\blots?\s*(?:n[°º]\s*)?([0-9]+)", title, re.I):
            if int(mention.group(1)) != expected_number or re.match(
                    r"\s*(?:,|et|ou|/|&)\s*[0-9]+", title[mention.end():], re.I):
                raise ValueError(_BAD)
        ids = _children(project, _B + "ID")
        if ids:
            identity = _value(project, _B + "ID")
            if (not 1 <= len(identity) <= 64
                    or any(ord(char) < 32 or char in "<>" for char in identity)):
                raise ValueError(_BAD)
            binding = {"internal_sha256": hashlib.sha256(identity.encode()).hexdigest(),
                       "title_sha256": hashlib.sha256(title.encode()).hexdigest()}
        else:
            identity = "title:" + title
            binding = {"title_sha256": hashlib.sha256(title.encode()).hexdigest()}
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
        binding = _identity(project, title, daily_project, seen, key)
        titles[key] = [("Titre", title, path + "/ProcurementProject/Name")]
        process = _one(node, _A + "TenderingProcess")
        base = path + "/TenderingProcess/"
        deadline = "TenderSubmissionDeadlinePeriod"
        questions = "AdditionalInformationRequestPeriod"
        selected = _period(_one(process, _A + deadline), base + deadline)
        choices = [(_DEADLINE, selected["raw"], selected["locator"])]
        contrasts_here = []
        if daily_project is None:
            other = _period(_one(process, _A + questions), base + questions)
            label = "Date limite de demande d’informations complémentaires"
            choices.append((label, other["raw"], other["locator"]))
            contrasts_here.append({**other, "lot": key, "label": label, "selected_locator": selected["locator"]})
        else:
            if _children(process, _A + questions):
                question = _period(_one(process, _A + questions), base + questions)
                qlabel = "Date limite de demande d’informations complémentaires"
                if question["offset"] != selected["offset"] or question["wall_deadline"] > selected["wall_deadline"]:
                    raise ValueError(_BAD)
                choices.append((qlabel, question["raw"], question["locator"]))
                contrasts_here.append({**question, "lot": key, "label": qlabel,
                                       "selected_locator": selected["locator"]})
            if _children(project, _B + "ID"):
                binding["internal_locator"] = path + "/ProcurementProject/ID"
            binding["title_locator"] = path + "/ProcurementProject/Name"
            if _children(process, _A + "OpenTenderEvent"):
                opening = _period(_one(process, _A + "OpenTenderEvent"), base + "OpenTenderEvent", opening=True)
                olabel = "Date d’ouverture des plis"
                if opening["offset"] != selected["offset"] or opening["wall_deadline"] < selected["wall_deadline"]:
                    raise ValueError(_BAD)
                choices.append((olabel, opening["raw"], opening["locator"]))
                contrasts_here.append({**opening, "lot": key, "label": olabel, "selected_locator": selected["locator"]})
        # Apply the user's agreed rule to the visible fields, never to raw markup.
        _pick(choices, selector)
        lots[key] = {**selected, "lot_locator": path + "/ID", **binding}
        contrasts.extend(contrasts_here)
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
    opening = next((row for row in contrasts if row["lot"] == key
                    and row.get("label") == "Date d’ouverture des plis"), None)
    if (opening is None or "internal_locator" not in lots[key]
            or lots[key].get("internal_sha256") != check or _wall(statement.groups()[1:6]) != lots[key]["wall_deadline"]
            or _wall(statement.groups()[6:]) != opening["wall_deadline"]):
        raise ValueError(_BAD)
    return {"declared_lots": [key], "declared_number": int(statement[1]), "text": text,
            "section_locator": _CHANGE_PATH + "/Change/ChangedSection/ChangedSectionIdentifier",
            "locator": _CHANGE_PATH + "/Change/ChangeDescription",
            "scope_locators": [_CHANGE_PATH + "/ChangeReason/ReasonDescription",
                               _BASE + "/ProcurementProject/ID", lots[key]["internal_locator"], opening["locator"]]}


_STRICT_CHANGE_PREFIX = "La section 5 concernant le lot n"
_STRICT_REASON_PREFIX = "A la suite de la modification des pièces du DCE concernant uniquement"
_NON_LOT_SECTION = re.compile(r"[A-Z][A-Z0-9_-]{0,31}")
_LOT_SCOPE = re.compile(r"\blots?\b|n[°º]\s*[0-9]", re.I)
_DEADLINE_CHANGE = re.compile(
    r"(?:date limite|date de limite|remise des offres|r[ée]ception des offres|dlro)[^.]{0,160}"
    r"(?:modifi\w*|r[ée]port\w*|prolong\w*|d[ée]cal\w*|au lieu|lire|prorog\w*|nouvelle|changement)"
    r"|(?:modifi\w*|r[ée]port\w*|prolong\w*|d[ée]cal\w*|au lieu|lire|prorog\w*|nouvelle|changement)"
    r"[^.]{0,160}(?:date limite|date de limite|remise des offres|r[ée]ception des offres|dlro)", re.I)
_NARRATIVE_ACTION = re.compile(
    r"(?:date limite|remise des offres|r[ée]ception des offres)[^.]{0,120}"
    r"(?:r[ée]port\w*|d[ée]cal\w*|prolong\w*|annul\w*)"
    r"|(?:r[ée]port\w*|d[ée]cal\w*|prolong\w*|annul\w*)[^.]{0,120}"
    r"(?:date limite|remise des offres|r[ée]ception des offres)", re.I)


def _daily_claims(
    project: str, changes: Element, reason: Element | None, lots: dict[str, Any],
    contrasts: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """Keep the strict prose rule and also read real eForms section lists.

    A real correction lists every touched section. Non-lot sections are not a
    deadline claim. For a lot section, the claim only names the explicit
    structural scope; review still compares the old and new deadline tables.
    """
    change_nodes = _children(changes, _AC + "Change")
    descriptions = []
    for node in change_nodes:
        found = _children(node, _BC + "ChangeDescription")
        if len(found) > 1:
            raise ValueError(_BAD)
        if found:
            descriptions.append(_value(node, _BC + "ChangeDescription", languageID="FRA"))
    reason_text = (" ".join(_value(reason, _BC + "ReasonDescription", languageID="FRA").split())
                   if reason is not None and _children(reason, _BC + "ReasonDescription") else "")
    strict = any(text.startswith(_STRICT_CHANGE_PREFIX) for text in descriptions) or reason_text.startswith(
        _STRICT_REASON_PREFIX)
    if strict:
        if reason is None:
            raise ValueError(_BAD)
        return [_daily_claim(project, changes, reason, lots, contrasts)]

    if not 1 <= len(change_nodes) <= 512:
        raise ValueError(_BAD)
    if reason is not None and _one(reason, _B + "ReasonCode").get("listName") != "change-corrig-justification":
        raise ValueError(_BAD)
    claims: list[dict[str, Any]] = []
    for index, change in enumerate(change_nodes, 1):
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
        path = _CHANGE_PATH + f"/Change[{index}]"
        reason_scope = [_CHANGE_PATH + "/ChangeReason/ReasonDescription"] if reason is not None else []
        deadline_change = has_description and _DEADLINE_CHANGE.search(text) is not None
        if len(keys) == 1:
            key = keys[0]
            if key in lots:
                claims.append({"declared_lots": [key], "text": text, "deadline_claim": deadline_change,
                               "locator": path + "/ChangeDescription",
                               "section_locator": path + "/ChangedSection/ChangedSectionIdentifier",
                               "scope_locators": [*reason_scope, lots[key]["locator"]]})
            elif not _NON_LOT_SECTION.fullmatch(key) or key.startswith("LOT-"):
                raise ValueError(_BAD)
            elif deadline_change:
                # A global PROCEDURE section can still narrate an explicit deadline
                # change. Treat it as an all-lot claim so review compares it to the table.
                claims.append({"declared_lots": sorted(lots), "text": text, "locator": path + "/ChangeDescription",
                               "section_locator": path + "/ChangedSection/ChangedSectionIdentifier",
                               "scope_locators": [lots[k]["locator"] for k in sorted(lots)]})
            else:
                claims.append({"declared_lots": [], "non_lot_scope": True, "text": text,
                               "locator": path + "/ChangeDescription",
                               "section_locator": path + "/ChangedSection/ChangedSectionIdentifier",
                               "scope_locators": reason_scope})
        else:
            if any(key not in lots and (not _NON_LOT_SECTION.fullmatch(key) or key.startswith("LOT-"))
                   for key in keys) or (deadline_change and _LOT_SCOPE.search(text)):
                raise ValueError(_BAD)
            # A multi-section real eForms change may touch visits, documents and lots together.
            # Its narrative without an explicit lot scope is not a per-lot deadline claim;
            # the structured lot table remains the sole authority for changed lots.
            claims.append({"declared_lots": [], "non_lot_scope": True, "deadline_claim": deadline_change,
                           "text": text, "locator": path + "/ChangeDescription",
                           "section_locator": path + "/ChangedSection",
                           "scope_identifiers": keys,
                           "scope_locators": [*reason_scope,
                                              *(lots[key]["locator"] for key in keys if key in lots)]})
    return claims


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


# The two clocks are not interchangeable. The question wall time in a lot Note carries no offset.
_STATED = r"[0-9]{2}/[0-9]{2}/[0-9]{4} "
_DUE_CLOCK = _STATED + r"[0-9]{2}:[0-9]{2}"
_QUERY_CLOCK = _STATED + r"à [0-9]{2}h[0-9]{2}"
_REPLACEMENTS = re.compile(
    rf'Date limite de r[ée]ception des offres : Au lieu de "({_DUE_CLOCK})" lire "({_DUE_CLOCK})"\. '
    rf'RENSEIGNEMENTS COMPL[ÉE]MENTAIRES EN COURS DE CONSULTATION : '
    rf'Au lieu de "({_QUERY_CLOCK})" lire "({_QUERY_CLOCK})"\.', re.I,
)
_QUERY = re.compile(
    r"Pour permettre au pouvoir adjudicateur de formuler une réponse en temps utile,\s+"
    rf"la demande devra parvenir au plus tard le ({_QUERY_CLOCK})\.", re.I,
)


_QUESTION_HEADING = re.compile(
    r"^[ \t]*RENSEIGNEMENTS COMPL[ÉE]MENTAIRES EN COURS DE CONSULTATION[ \t]*:", re.M,
)
_NEXT_HEADING = re.compile(
    r"^[ \t]*(?:PR[ÉE]SENTATION DES CANDIDATURES|MODALIT[ÉE]S DE CANDIDATURE|DOCUMENTS [AÀ] FOURNIR)[ \t]*:", re.M,
)
_INQUIRY_START = re.compile(
    r"(?:Cf\. article [0-9]{1,3} du RC\. )?"
    r"(?:Demandez les renseignements complémentaires par écrit|"
    r"Pour obtenir (?:tous )?les renseignements complémentaires"
    r"(?: qui leur seraient nécessaires au cours de leur étude)?, "
    r"(?:écrire au service|les candidats (?:doivent|devront) faire parvenir une demande écrite"
    r"(?: sur la plateforme des achats de l['’][EÉ]tat(?: \(PLACE\))?)?))\.", re.I,
)
_INQUIRY_END = re.compile(
    r"(?:Merci|Fin des précisions|"
    r"Les demandes (?:tardives|jugées tardives|reçues hors délai) "
    r"(?:ne seront pas (?:traitées|prises en compte)|"
    r"n['’]engagent pas le pouvoir adjudicateur(?: et ne peuvent avoir de conséquence sur la validité de la procédure)?))\.",
    re.I,
)


# Accept a reference to when the *documents* may be edited, never a new date assignment.
_EDIT_WINDOW = re.compile(
    r"(?:^|(?<=\. ))(?:Le pouvoir adjudicateur|L['’]acheteur)"
    r"(?: se réserve le droit d['’]| peut )apporter,? au plus tard le jour calendaire"
    r" suivant la date limite pour poser des questions,? des modifications(?: de détails?)?"
    r" au dossier de consultation\.", re.I,
)
# Neither a second time-bearing topic nor a reference between sections can be resolved
# by this profile. Even a positive statement or a repeated statement remains unsupported.
_OTHER_TOPIC = re.compile(
    r"\b(?:dates?|horaires?|heures?|delais?|echeances?|calendriers?|jours?|[0-9]{1,2}h|"
    r"questions?|demandes?|remise|reception|depot|(?:renseignements|informations) complementaires|"
    r"ci (?:dessus|dessous|avant|apres|contre)|plus (?:haut|bas)|precedent\w*|precite\w*|"
    r"sus(?:vise|dit|mentionne)\w*|rubriques?|paragraphes?|alineas?|"
    r"(?:ce|cette|ces) (?:disposition|indication|information|mention|regle|clause)\w*)\b",
)


def _check_surrounding_sections(prefix: str, following: str) -> None:
    if following:
        # A heading-like prefix followed by a qualifier is not an independent section.
        introduction = following.partition(":")[2].partition("\n")[0].strip()
        if not re.fullmatch(r"(?:Cf\. (?:partie [IVX]{1,6}|article [0-9]{1,3}) du RC|"
                            r"(?:Lettre|Dossier|Pièces?) à fournir)\.", introduction, re.I):
            raise ValueError(_BAD)
    prior = _EDIT_WINDOW.sub("", " ".join(prefix.split()), count=1)
    folded = unicodedata.normalize("NFKD", prior + " " + following).casefold()
    text = re.sub(r"[\W_]+", " ", "".join(c for c in folded if not unicodedata.combining(c)))
    if (_OTHER_TOPIC.search(text)
            or re.search(r"\b[0-9]{1,2} (?:janvier|fevrier|mars|avril|mai|juin|juillet|aout|septembre|"
                         r"octobre|novembre|decembre)\b", text)):
        raise ValueError(_BAD)


def _question_context(note: str, found: re.Match[str]) -> None:
    """Require the complete request and any qualification, not merely a matching date in two similar notes."""
    heads = list(_QUESTION_HEADING.finditer(note))
    start, end = 0, len(note)
    if heads:
        if len(heads) != 1:
            raise ValueError(_BAD)
        start = heads[0].end()
        following = _NEXT_HEADING.search(note, start)
        if following:
            end = following.start()
        _check_surrounding_sections(note[:heads[0].start()], note[end:])
    if not start <= found.start() < found.end() <= end:
        raise ValueError(_BAD)
    before = " ".join(note[start:found.start()].split())
    after = " ".join(note[found.end():end].split())
    if not _INQUIRY_START.fullmatch(before) or (after and not _INQUIRY_END.fullmatch(after)):
        raise ValueError(_BAD)


def _stated_wall(text: str) -> str:
    fmt = "%d/%m/%Y à %Hh%M" if " à " in text else "%d/%m/%Y %H:%M"
    try:
        return datetime.strptime(text, fmt).isoformat()
    except ValueError as exc:
        raise ValueError(_BAD) from exc


def _single_lot(
    notice: Element, project: Element, node: Element, published: str, selector: str,
) -> tuple[dict[str, Any], list[dict[str, str]], str]:
    path = _BASE + "/ProcurementProjectLot[1]"
    key = _value(node, _B + "ID", schemeName="Lot")
    sub = _one(node, _A + "ProcurementProject")
    identity = _value(sub, _B + "ID")
    name = _value(sub, _B + "Name", languageID="FRA")
    description = _value(sub, _B + "Description", languageID="FRA")
    if (not re.fullmatch(r"LOT-[0-9]{4}", key) or key == "LOT-0000"
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,96}", identity) or identity != _value(project, _B + "ID")
            or name != _value(project, _B + "Name", languageID="FRA")
            or re.search(r"\b(?:lots?\s+(?:n[°º]\s*)?|n[°º]\s*)[0-9]", name, re.I)):
        raise ValueError(_BAD)
    note = _value(sub, _B + "Note", languageID="FRA")
    found = _QUERY.search(note)
    if (not found
            or len(re.findall(r"\b[0-9]{1,2}[/.–-][0-9]{1,2}[/.–-][0-9]{2,4}\b", note)) != 1
            or len(re.findall(r"\b[0-9]{1,2}\s*[:h]\s*[0-9]{2}\b", note, re.I)) != 1
            or re.search(r"\b(?:annul\w*|report\w*|prolong\w*|décal\w*|date limite(?! pour poser des questions))\b",
                         " ".join(note.split()), re.I)):
        raise ValueError(_BAD)
    _question_context(note, found)
    # Only this exact timestamp may differ. No other change in the lot note is authorized.
    frame = note[:found.start(1)] + "\0" + note[found.end(1):]
    context = hashlib.sha256("\0".join((identity, name, description, frame)).encode()).hexdigest()
    process = _one(node, _A + "TenderingProcess")
    if _children(process, _A + "AdditionalInformationRequestPeriod") or _children(process, _A + "OpenTenderEvent"):
        raise ValueError(_BAD)
    deadline = "TenderSubmissionDeadlinePeriod"
    selected = _period(_one(process, _A + deadline), path + "/TenderingProcess/" + deadline)
    inquiry = _stated_wall(found[1])
    issue = _value(notice, _B + "IssueDate")
    match = re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2})" + _ZONE, issue)
    if (not match or match[2].replace("Z", "+00:00") != selected["offset"]
            or date.fromisoformat(match[1]) > date.fromisoformat(published)
            or inquiry[:10] < published or inquiry >= selected["wall_deadline"]):
        raise ValueError(_BAD)
    locator = path + "/ProcurementProject/Note"
    label = "Date limite de demande d’informations complémentaires"
    _pick([(_DEADLINE, selected["raw"], selected["locator"]), (label, found[1], locator)], selector)
    contrast = {"role": "unverified_question_mention", "raw": found[1], "offset": "unknown", "locator": locator,
                "label": label, "lot": key, "selected_locator": selected["locator"]}
    row = {**selected, "lot_locator": path + "/ID", "lot_context": context, "questions_present": False,
           "internal_locator": path + "/ProcurementProject/ID", "title_locator": path + "/ProcurementProject/Name"}
    return {key: row}, [contrast], issue


def _single_claim(
    changes: Element, reason: Element, lots: dict[str, Any], question: dict[str, str], issue: str,
) -> dict[str, Any]:
    change = _one(changes, _AC + "Change")
    section = _one(change, _AC + "ChangedSection")
    key = _value(section, _BC + "ChangedSectionIdentifier")
    document_date = _value(change, _BC + "ProcurementDocumentsChangeDate")
    why = " ".join(_value(reason, _BC + "ReasonDescription", languageID="FRA").split())
    if (len(changes) != 3 or len(change) != 4 or len(section) != 1 or key not in lots or len(reason) != 2
            or any((elem.text or "").strip() or any((x.tail or "").strip() for x in elem)
                   for elem in (changes, change, section, reason))
            or _one(reason, _B + "ReasonCode").get("listName") != "change-corrig-justification"
            or _value(change, _BC + "ProcurementDocumentsChangeIndicator") != "true" or document_date != issue
            or not re.fullmatch(r"REPORT DE LA DATE LIMITE DE R[ÉE]CEPTION DES OFFRES", why, re.I)):
        raise ValueError(_BAD)
    text = " ".join(_value(change, _BC + "ChangeDescription", languageID="FRA").split())
    match = _REPLACEMENTS.fullmatch(text)
    if not match:
        raise ValueError(_BAD)
    old, new, old_question, new_question = map(_stated_wall, match.groups())
    if (old >= new or old_question >= new_question or new != lots[key]["wall_deadline"]
            or match[4] != question["raw"]):
        raise ValueError(_BAD)
    return {"declared_lots": [key], "text": text, "locator": _CHANGE_PATH + "/Change/ChangeDescription",
            "section_locator": _CHANGE_PATH + "/Change/ChangedSection/ChangedSectionIdentifier",
            "previous_deadline": old, "previous_question_mention": match[3], "document_change_date": document_date,
            "scope_locators": [_CHANGE_PATH + "/ChangeReason/ReasonDescription",
                               _CHANGE_PATH + "/Change/ProcurementDocumentsChangeIndicator",
                               _CHANGE_PATH + "/Change/ProcurementDocumentsChangeDate", question["locator"]]}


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



_WEB_ID = r"[0-9]{2}-[0-9]{1,8}"
_CITE_PREFIX = "cf. Informations complémentaires de l'"
_CITATION = re.compile(
    rf"avis rectificatif ([1-9][0-9]?) BOAMP n°({_WEB_ID}) et JOUE n°([0-9]{{1,8}}-[0-9]{{4}})"
    r" publiés le ([0-9]{2}/[0-9]{2}/[0-9]{4})"
)
_CUMULATIVE_CHANGE_FIELD = re.compile(
    r"La rubrique suivante a été modifiée pour chaque lot\s*:\s*5\.1\.12 "
    r"Date limite de réception des offres\.", re.I,
)
_CUMULATIVE_DELAY = re.compile(
    r"Suite à l['’]envoi du courrier à tous les candidats du ([0-9]{1,2}) ([a-zéû]+) ([0-9]{4}), "
    rf"la date limite de remise des offres est reportée pour l['’]ensemble des lots au {_STAMP} locales\.",
    re.I,
)
_CUMULATIVE_UBL_SKIP = frozenset({
    (_B + "ID",), (_B + "VersionID",), (_B + "IssueDate",), (_B + "IssueTime",),
    (_A + "ProcurementProjectLot",),
    (_A + "ProcurementProject", _B + "Description"),
    (_A + "ProcurementProject", _B + "Note"),
    (_X + "UBLExtensions", _X + "UBLExtension", _X + "ExtensionContent", _EXT + "EformsExtension", _AC + "Changes"),
})
_CUMULATIVE_LOT_SKIP = frozenset({
    (_A + "TenderingProcess", _A + "TenderSubmissionDeadlinePeriod", _B + "EndDate"),
    (_A + "TenderingProcess", _A + "TenderSubmissionDeadlinePeriod", _B + "EndTime"),
})


def _xml_context_digest(node: Element, skip: frozenset[tuple[str, ...]]) -> str:
    """Retain all non-exempt UBL content, including foreign tags and attributes."""
    def canon(n: Element, path: tuple[str, ...]) -> tuple[Any, ...]:
        return (n.tag, sorted(n.attrib.items()), (n.text or "").strip(), (n.tail or "").strip(),
                [canon(k, path + (k.tag,)) for k in n if path + (k.tag,) not in skip])

    return hashlib.sha256(json.dumps(canon(node, ()), ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _closed_meta(node: Element, expected: dict[str, str] | None = None, *, scalar: bool = False) -> None:
    # A skipped context field must not hide arbitrary attributes, children or mixed text.
    if (node.attrib != (expected or {}) or (node.tail or "").strip()
            or (len(node) if scalar else (node.text or "").strip())):
        raise ValueError(_BAD)


def _closed_value(node: Element, name: str, **expected: str) -> str:
    _closed_meta(_one(node, name), expected, scalar=True)
    return _value(node, name, **expected)


def _notice_issue(notice: Element, published: str) -> datetime:
    # The issuance clock is distinct from the recipient deadline and may change offsets.
    issued_date = _closed_value(notice, _B + "IssueDate")
    issued_time = _closed_value(notice, _B + "IssueTime")
    day = re.fullmatch(rf"(\d{{4}}-\d{{2}}-\d{{2}}){_ZONE}", issued_date)
    clock = re.fullmatch(rf"(\d{{2}}:\d{{2}}:\d{{2}}(?:\.\d{{1,6}})?){_ZONE}", issued_time)
    if not day or not clock or day[1] > published or "-00:00" in (day[2], clock[2]):
        raise ValueError(_BAD)
    offset = day[2].replace("Z", "+00:00")
    if offset != clock[2].replace("Z", "+00:00"):
        raise ValueError(_BAD)
    return datetime.fromisoformat(day[1] + "T" + clock[1] + offset)


def _history_citations(project: Element, known: set[str], published: str) -> list[dict[str, str]]:
    # Bibliographic text is recognizable metadata, not the direct predecessor authority.
    # Only this closed grammar is exempted from the ordinary non-deadline comparison.
    cited_nodes = [_one(project, _B + suffix) for suffix in ("Description", "Note")]
    if any(node.attrib != {"languageID": "FRA"} or (node.tail or "").strip() for node in cited_nodes):
        raise ValueError(_BAD)
    note = " ".join(_value(project, _B + "Note", languageID="FRA").split())
    description = " ".join(_value(project, _B + "Description", languageID="FRA").split())
    if note != description or not note.startswith(_CITE_PREFIX):
        raise ValueError(_BAD)
    terms = re.split(r"(?:, | et )(?=avis rectificatif )", note[len(_CITE_PREFIX):])
    if (not 1 <= len(terms) <= 31
            or (", ".join(terms[:-1]) + " et " + terms[-1] if len(terms) > 1 else terms[0])
            != note[len(_CITE_PREFIX):]):
        raise ValueError(_BAD)
    result = []
    read_ids: set[str] = set()
    last_date = ""
    for number, term in enumerate(terms, 1):
        match = _CITATION.fullmatch(term)
        if not match:
            raise ValueError(_BAD)
        ordinal, idweb, publication_number, literal_date = match.groups()
        cited_date = datetime.strptime(literal_date, "%d/%m/%Y").date().isoformat()
        if (int(ordinal) != number or idweb not in known or idweb in read_ids
                or not last_date < cited_date < published
                or publication_number.rsplit("-", 1)[1] != cited_date[:4]
                or idweb.split("-", 1)[0] != cited_date[2:4]):
            raise ValueError(_BAD)
        result.append({"idweb": idweb, "published": cited_date, "unverified_publication_ref": publication_number})
        read_ids.add(idweb)
        last_date = cited_date
    return result


_REAL_ARCHIVE_PREFIX = "https://echanges.dila.gouv.fr/OPENDATA/BOAMP/FluxHistorique/Boamp_v240/"
_REAL_CUSTOMIZATIONS = ("eforms-sdk-1.10", "eforms-sdk-1.12", "eforms-sdk-1.13", "eforms-sdk-1.14")


def _optional_period(process: Element, name: str, base: str, *, opening: bool = False) -> dict[str, str] | None:
    if not _children(process, _A + name):
        return None
    return _period(_one(process, _A + name), base + name, opening=opening)


def _standard_archive_notice(data: bytes, selector: str, source: str) -> dict[str, Any]:
    """Read an archived, real BOAMP 3.2.5 standard notice without weakening the strict paths.

    The strict profile above encodes special rectification grammars. Real standard
    notices use ordinary lot titles, optional per-lot notes and may carry only a
    ChangedNoticeIdentifier when the deadline changes. This fallback accepts only
    archived files with normative identity, explicit lot tables and strict date
    parsing; it never infers a lot from prose and rejects an unreviewed reason code."""
    root = _tree(data)
    body = _one(root, "DONNEES")
    envelope = _one(body, "EFORMS")
    notice = _one(envelope, "ContractNotice")
    if _value(notice, _B + "CustomizationID") not in _REAL_CUSTOMIZATIONS:
        raise ValueError(_BAD)
    management = _one(root, "GESTION")
    indexation = _one(management, "INDEXATION")
    if _value(indexation, "SCHEMA") != "3.2.5":
        raise ValueError(_BAD)
    ref = _one(management, "REFERENCE")
    web = _value(ref, "IDWEB")
    published = _value(indexation, "DATE_PUBLICATION")
    suffix = published.replace("-", "/") + "/" + web + ".xml"
    if (not re.fullmatch(r"[0-9]{2}-[0-9]{1,8}", web) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", published)
            or source != _REAL_ARCHIVE_PREFIX + suffix):
        raise ValueError(_BAD)
    date.fromisoformat(published)
    procedure = _value(notice, _B + "ContractFolderID").lower()
    revision = _value(notice, _B + "ID", schemeName="notice-id").lower() + "-" + _value(notice, _B + "VersionID")
    if not re.fullmatch(_ID, procedure) or not re.fullmatch(_ID + "-[0-9]{2}", revision):
        raise ValueError(_BAD)
    nodes = _children(notice, _A + "ProcurementProjectLot")
    if not 1 <= len(nodes) <= 512:
        raise ValueError(_BAD)
    lots: dict[str, Any] = {}
    contrasts: list[dict[str, str]] = []
    for i, node in enumerate(nodes, 1):
        path = f"{_BASE}/ProcurementProjectLot[{i}]"
        key = _value(node, _B + "ID", schemeName="Lot")
        if key in lots or not re.fullmatch("LOT-[0-9]{4}", key):
            raise ValueError(_BAD)
        project = _one(node, _A + "ProcurementProject")
        title = _value(project, _B + "Name", languageID="FRA")
        if not title.strip():
            raise ValueError(_BAD)
        process = _one(node, _A + "TenderingProcess")
        base = path + "/TenderingProcess/"
        deadline = "TenderSubmissionDeadlinePeriod"
        selected = _period(_one(process, _A + deadline), base + deadline)
        choices = [(_DEADLINE, selected["raw"], selected["locator"])]
        question = _optional_period(process, "AdditionalInformationRequestPeriod", base)
        if question is not None:
            qlabel = "Date limite de demande d’informations complémentaires"
            if question["offset"] != selected["offset"] or question["wall_deadline"] > selected["wall_deadline"]:
                raise ValueError(_BAD)
            choices.append((qlabel, question["raw"], question["locator"]))
            contrasts.append({**question, "lot": key, "label": qlabel, "selected_locator": selected["locator"]})
        opening = _optional_period(process, "OpenTenderEvent", base, opening=True)
        if opening is not None:
            olabel = "Date d’ouverture des plis"
            if (opening["offset"] != selected["offset"]
                    or opening["wall_deadline"] < selected["wall_deadline"]):
                raise ValueError(_BAD)
            choices.append((olabel, opening["raw"], opening["locator"]))
            contrasts.append({**opening, "lot": key, "label": olabel, "selected_locator": selected["locator"]})
        _pick(choices, selector)
        ids = _children(project, _B + "ID")
        identity = _value(project, _B + "ID") if ids else None
        title_hash = hashlib.sha256(title.encode()).hexdigest()
        lots[key] = {**selected, "lot_locator": path + "/ID",
                     "title_locator": path + "/ProcurementProject/Name",
                     "internal_locator": path + "/ProcurementProject/ID" if ids else None,
                     "internal_id": identity, "title_sha256": title_hash,
                     "lot_context": hashlib.sha256((procedure + "\0" + key + "\0" + title).encode()).hexdigest(),
                     "nondeadline_context": hashlib.sha256(
                         json.dumps([title, identity], ensure_ascii=False).encode()).hexdigest()}
    locations = {"procedure": _BASE + "/ContractFolderID", "revision": _BASE + "/ID",
                 "version": _BASE + "/VersionID", "idweb": _REF + "/IDWEB",
                 "published": "/ann/GESTION/INDEXATION/DATE_PUBLICATION"}
    result: dict[str, Any] = {"procedure": procedure, "revision": revision, "idweb": web, "published": published,
                              "locations": locations, "lots": lots, "contrasts": contrasts, "claims": [],
                              "standard_archive": True}
    extension = _one(notice, _X + "UBLExtensions", _X + "UBLExtension", _X + "ExtensionContent",
                     _EXT + "EformsExtension")
    if _children(extension, _AC + "Changes") or _children(ref, "ANNONCE_ANTERIEUR"):
        changes = _one(extension, _AC + "Changes")
        parent = _value(changes, _BC + "ChangedNoticeIdentifier").lower()
        previous_nodes = _children(ref, "ANNONCE_ANTERIEUR")
        if not previous_nodes:
            raise ValueError(_BAD)
        previous_ids = [_value(node, "IDWEB") for node in previous_nodes]
        previous = previous_ids[-1]
        if (not (re.fullmatch(_ID + "-[0-9]{2}", parent) or re.fullmatch(r"[0-9]{6}-[0-9]{4}", parent))
                or any(not re.fullmatch("[0-9]{2}-[0-9]{1,8}", item) or item == web for item in previous_ids)
                or len(set(previous_ids)) != len(previous_ids)):
            raise ValueError(_BAD)
        locations["parent"] = _CHANGE_PATH + "/ChangedNoticeIdentifier"
        locations["parent_idweb"] = _REF + "/ANNONCE_ANTERIEUR/IDWEB"
        reason_nodes = _children(changes, _AC + "ChangeReason")
        if len(reason_nodes) > 1:
            raise ValueError(_BAD)
        reason = reason_nodes[0] if reason_nodes else None
        if (reason is not None and _value(reason, _B + "ReasonCode") != "cor-buy"
                and _one(reason, _B + "ReasonCode").get("listName") != "change-corrig-justification"):
            raise ValueError(_BAD)
        change_nodes = _children(changes, _AC + "Change")
        if change_nodes:
            project_nodes = _children(notice, _A + "ProcurementProject")
            project_ref = _value(project_nodes[0], _B + "ID") if project_nodes else ""
            result["claims"] = _daily_claims(project_ref, changes, reason, lots, contrasts)
        elif len(changes) != 1:
            raise ValueError(_BAD)
        result.update(parent=parent, parent_idweb=previous)
        if len(previous_ids) > 1:
            result["wrapper_history"] = previous_ids
    return result


def parse_dila_notice(
    data: bytes, selector: str, source: str, *, allow_cumulative_day: bool = False,
) -> dict[str, Any]:
    if source.startswith(_REAL_ARCHIVE_PREFIX):
        # Use one consistent reader for real archived snapshots. Otherwise an
        # original accepted by the strict legacy profile and its correction read
        # by the standard profile would expose different identity fields.
        try:
            return _standard_archive_notice(data, selector, source)
        except ValueError:
            pass
    try:
        return _parse_dila_notice_strict(data, selector, source, allow_cumulative_day=allow_cumulative_day)
    except DilaFormatGateError:
        raise


def _cumulative_claim(
    changes: Element, lots: dict[str, Any], published: str, issue: datetime,
) -> dict[str, Any]:
    change = _one(changes, _AC + "Change")
    reason = _one(changes, _AC + "ChangeReason")
    sections = _children(change, _AC + "ChangedSection")
    # Changes is excluded from the stable comparison only after this closed vocabulary
    # accounts for every scalar, attribute and character (including XML tails).
    for node in (changes, change, reason, *sections):
        _closed_meta(node)
    if ([node.tag for node in changes] != [_BC + "ChangedNoticeIdentifier", _AC + "Change", _AC + "ChangeReason"]
            or [node.tag for node in reason] != [_B + "ReasonCode", _BC + "ReasonDescription"]
            or [node.tag for node in change] != [
                *(_BC + f for f in ("ChangeDescription", "ProcurementDocumentsChangeDate",
                                    "ProcurementDocumentsChangeIndicator")),
                *([_AC + "ChangedSection"] * len(sections)),
            ]):
        raise ValueError(_BAD)
    text = " ".join(_closed_value(reason, _BC + "ReasonDescription", languageID="FRA").split())
    wording = " ".join(_closed_value(change, _BC + "ChangeDescription", languageID="FRA").split())
    match = _CUMULATIVE_DELAY.fullmatch(text)
    doc_date = _closed_value(change, _BC + "ProcurementDocumentsChangeDate")
    doc_day = re.fullmatch(rf"(\d{{4}}-\d{{2}}-\d{{2}}){_ZONE}", doc_date)
    if (len(sections) != len(lots) or not match or not doc_day
            or not _CUMULATIVE_CHANGE_FIELD.fullmatch(wording)
            or _closed_value(reason, _B + "ReasonCode", listName="change-corrig-justification") != "cor-buy"
            or _closed_value(change, _BC + "ProcurementDocumentsChangeIndicator") != "true"):
        raise ValueError(_BAD)
    letter = _wall((*match.groups()[:3], "00", "00"))[:10]
    target = _wall(match.groups()[3:])
    if (doc_day[1] != letter or not letter <= issue.date().isoformat() <= published < target[:10]
            or doc_day[2] == "-00:00"
            or any(row["wall_deadline"] != target or row["offset"] != doc_day[2].replace("Z", "+00:00")
                   for row in lots.values())):
        raise ValueError(_BAD)
    locators = {}
    for index, section in enumerate(sections, 1):
        key = _closed_value(section, _BC + "ChangedSectionIdentifier")
        if len(section) != 1 or key not in lots or key in locators:
            raise ValueError(_BAD)
        locators[key] = _CHANGE_PATH + f"/Change/ChangedSection[{index}]/ChangedSectionIdentifier"
    return {"locator": _CHANGE_PATH + "/ChangeReason/ReasonDescription", "text": text,
            "basis": "BT-762 + BT-141 + all BT-13716 + per-lot BT-131",
            "declared_lots": sorted(locators), "scope_locators": [locators[k] for k in sorted(locators)],
            "document_change_metadata": {"raw_date": doc_date,
                                         "locator": _CHANGE_PATH + "/Change/ProcurementDocumentsChangeDate"}}


def _cumulative_day(
    notice: Element, project: Element, ref: Element, indexation: Element, extension: Element, selector: str, *,
    procedure: str, revision: str, web: str, published: str,
) -> dict[str, Any]:
    _value(project, _B + "Name", languageID="FRA")
    _closed_value(notice, _B + "ID", schemeName="notice-id")
    _closed_value(notice, _B + "VersionID")
    _closed_value(notice, _B + "ContractFolderID")
    _closed_value(indexation, "DATE_PUBLICATION")
    _closed_meta(ref)
    _closed_value(ref, "IDWEB")
    reference_type = _one(ref, "TYPE_AVIS")
    _closed_meta(reference_type)
    for c in reference_type:
        _closed_meta(c)
    issue = _notice_issue(notice, published)
    history_nodes = _children(ref, "ANNONCE_ANTERIEUR")
    for entry in history_nodes:
        _closed_meta(entry)
    history = [_closed_value(entry, "IDWEB") for entry in history_nodes]
    if (not 2 <= len(history) <= 32 or len(history) != len(set(history))
            or [node.tag for node in ref] != ["IDWEB", "TYPE_AVIS", *(["ANNONCE_ANTERIEUR"] * len(history))]
            or [c.tag for c in reference_type] != ["FAMILLE", "PERIMETRE", "NATURE", "STATUT"]
            or any(len(node) != 1 for node in history_nodes)
            or any(not re.fullmatch(_WEB_ID, item) or item == web for item in history)):
        raise ValueError(_BAD)
    citations = _history_citations(project, set(history), published)
    changes = _one(extension, _AC + "Changes")
    parent = _closed_value(changes, _BC + "ChangedNoticeIdentifier").lower()
    if not re.fullmatch(_ID + "-[0-9]{2}", parent):
        raise ValueError(_BAD)
    parent_uuid, parent_version = parent.rsplit("-", 1)
    current_uuid, current_version = revision.rsplit("-", 1)
    if parent_uuid == current_uuid and int(parent_version) >= int(current_version):
        raise ValueError(_BAD)
    nodes = _children(notice, _A + "ProcurementProjectLot")
    lots, contrasts = _technical_lots(nodes, selector)
    if contrasts or any(row["internal_id"] is not None for row in lots.values()):
        raise ValueError(_BAD)
    for node in nodes:
        key = _value(node, _B + "ID", schemeName="Lot")
        period = _one(node, _A + "TenderingProcess", _A + "TenderSubmissionDeadlinePeriod")
        if (set(child.tag for child in period) != {_B + "EndDate", _B + "EndTime"}
                or any(leaf.attrib or (leaf.tail or "").strip() for leaf in period)):
            raise ValueError(_BAD)
        lots[key]["nondeadline_context"] = _xml_context_digest(node, _CUMULATIVE_LOT_SKIP)
    claim = _cumulative_claim(changes, lots, published, issue)
    return {"procedure": procedure, "revision": revision, "idweb": web, "published": published,
            "parent": parent, "project_internal_id": None, "notice_issued": issue.isoformat(),
            "reference_type_context": _xml_context_digest(reference_type, frozenset()),
            "wrapper_history": sorted(history), "history_citations": citations,
            "daily_all_context": _xml_context_digest(notice, _CUMULATIVE_UBL_SKIP),
            "locations": {"procedure": _BASE + "/ContractFolderID", "revision": _BASE + "/ID",
                          "version": _BASE + "/VersionID", "idweb": _REF + "/IDWEB",
                          "published": "/ann/GESTION/INDEXATION/DATE_PUBLICATION",
                          "notice_issue_date": _BASE + "/IssueDate", "notice_issue_time": _BASE + "/IssueTime",
                          "parent": _CHANGE_PATH + "/ChangedNoticeIdentifier",
                          "wrapper_history": _REF + "/ANNONCE_ANTERIEUR/IDWEB",
                          "history_citations": _BASE + "/ProcurementProject/Note"},
            "lots": lots, "contrasts": [], "claims": [claim]}


def _daily_technical_text(node: Element) -> str:
    if node.attrib or (node.text or "").strip() or (node.tail or "").strip():
        raise ValueError(_BAD)
    children = list(node)
    if len(children) == 1:
        return _daily_technical_text(children[0])
    if children:
        raise ValueError(_BAD)
    # DILA encodes these type codes as empty tag names, sometimes nested once.
    value = node.tag.rsplit("}", 1)[-1]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise ValueError(_BAD)
    return value


def _daily_technical(
    notice: Element, project: Element, ref: Element, indexation: Element, extension: Element, selector: str, *,
    procedure: str, revision: str, web: str, published: str,
) -> dict[str, Any]:
    """Narrow daily profile with explicit per-lot narratives and no project internal ID."""
    if _children(project, _B + "ID"):
        raise ValueError(_BAD)
    _value(project, _B + "Name", languageID="FRA")
    _value(project, _B + "Description", languageID="FRA")
    if _children(project, _B + "Note"):
        note = " ".join(_value(project, _B + "Note", languageID="FRA").split())
        if _NARRATIVE_ACTION.search(note):
            raise ValueError(_BAD)
    _closed_value(notice, _B + "ID", schemeName="notice-id")
    _closed_value(notice, _B + "VersionID")
    _closed_value(notice, _B + "ContractFolderID")
    _closed_value(indexation, "DATE_PUBLICATION")
    issue = _notice_issue(notice, published)
    history_nodes = _children(ref, "ANNONCE_ANTERIEUR")
    if len(history_nodes) > 1:
        raise ValueError(_BAD)
    for entry in history_nodes:
        _closed_meta(entry)
    history = [_closed_value(entry, "IDWEB") for entry in history_nodes]
    if (len(history) != len(set(history)) or any(not re.fullmatch(_WEB_ID, item) or item == web for item in history)
            or [node.tag for node in ref] != ["IDWEB", "TYPE_AVIS", *(["ANNONCE_ANTERIEUR"] * len(history))]):
        raise ValueError(_BAD)
    kinds = _one(ref, "TYPE_AVIS")
    if ([node.tag for node in kinds] != ["FAMILLE", "PERIMETRE", "NATURE", "STATUT"]
            or any(not _daily_technical_text(node) for node in kinds)):
        raise ValueError(_BAD)
    nodes = _children(notice, _A + "ProcurementProjectLot")
    lots, contrasts = _technical_lots(nodes, selector)
    if contrasts or any(row.get("internal_id") is not None for row in lots.values()):
        raise ValueError(_BAD)
    result: dict[str, Any] = {
        "procedure": procedure, "revision": revision, "idweb": web, "published": published,
        "notice_issued": issue.isoformat(), "lots": lots, "contrasts": contrasts, "claims": [],
        "locations": {"procedure": _BASE + "/ContractFolderID", "revision": _BASE + "/ID",
                       "version": _BASE + "/VersionID", "idweb": _REF + "/IDWEB",
                       "published": "/ann/GESTION/INDEXATION/DATE_PUBLICATION"},
    }
    changes_nodes = _children(extension, _AC + "Changes")
    if changes_nodes:
        changes = _one(extension, _AC + "Changes")
        parent = _closed_value(changes, _BC + "ChangedNoticeIdentifier").lower()
        if not (re.fullmatch(_ID + "-[0-9]{2}", parent) or re.fullmatch(r"[0-9]{6}-[0-9]{4}", parent)):
            raise ValueError(_BAD)
        reasons = _children(changes, _AC + "ChangeReason")
        if len(reasons) > 1:
            raise ValueError(_BAD)
        result["claims"] = _daily_claims("", changes, reasons[0] if reasons else None, lots, contrasts)
        result["parent"] = parent
        if history:
            result["parent_idweb"] = history[-1]
            result["locations"]["parent"] = _CHANGE_PATH + "/ChangedNoticeIdentifier"
            result["locations"]["parent_idweb"] = _REF + "/ANNONCE_ANTERIEUR/IDWEB"
    else:
        if _children(ref, "ANNONCE_ANTERIEUR"):
            raise ValueError(_BAD)
    return result



def _parse_dila_notice_strict(
    data: bytes, selector: str, source: str, *, allow_cumulative_day: bool = False,
) -> dict[str, Any]:
    root = _tree(data)
    body = _one(root, "DONNEES")
    envelope = _one(body, "EFORMS")
    notice = _one(envelope, "ContractNotice")
    if (len(body) != 1 or len(envelope) != 1 or _value(notice, _B + "UBLVersionID") != "2.3"
            or _value(notice, _B + "CustomizationID") not in _CUSTOMIZATIONS
            or _value(notice, _B + "NoticeLanguageCode") != "FRA"):
        raise ValueError(_BAD)
    management = _one(root, "GESTION")
    ref = _one(management, "REFERENCE")
    web = _value(ref, "IDWEB")
    indexation = _one(management, "INDEXATION")
    published = _value(indexation, "DATE_PUBLICATION")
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
        project_ids = _children(project, _B + "ID")
        if not project_ids:
            if allow_cumulative_day:
                try:
                    return _cumulative_day(notice, project, ref, indexation, extension, selector, procedure=procedure,
                                           revision=revision, web=web, published=published)
                except ValueError:
                    try:
                        return _daily_technical(notice, project, ref, indexation, extension, selector,
                                                procedure=procedure, revision=revision, web=web, published=published)
                    except ValueError as exc:
                        raise DilaFormatGateError(
                            "daily_project_id_missing",
                            "已读取 DILA 日档 XML，但缺少唯一项目内部 ID（ProcurementProject/ID），"
                            "且未满足可独立核对的累计全标格式；不使用采购程序 ID 代填，原件保留待核。",
                        ) from exc
            raise DilaFormatGateError(
                "daily_project_id_missing",
                "已读取 DILA 日档 XML，但不含唯一的项目内部 ID（ProcurementProject/ID）；"
                "不会用采购程序 ID 替代，原件保留待核。",
            )
        if len(project_ids) != 1:
            raise DilaFormatGateError(
                "daily_project_id_ambiguous",
                "已读取 DILA 日档 XML，但不含唯一的项目内部 ID（ProcurementProject/ID）；"
                "不会用采购程序 ID 替代，原件保留待核。",
            )
        daily_project = _value(project, _B + "ID")
        notes = _children(project, _B + "Note")
        note = " ".join(_value(project, _B + "Note", languageID="FRA").split()) if notes else ""
        # Descriptive deadline restatements are not instructions. Keep refusing an
        # explicit narrative change in this project-note field instead of projecting
        # its prose onto every lot; the structured lot table remains authoritative.
        if (not re.fullmatch(r"[A-Za-z0-9._ /-]{1,96}", daily_project)
                or _NARRATIVE_ACTION.search(note)):
            raise ValueError(_BAD)
    nodes = _children(notice, _A + "ProcurementProjectLot")
    if not 1 <= len(nodes) <= 512:
        raise ValueError(_BAD)
    technical = daily_project is None and all(
        not _LOT_NO.match(_value(_one(lot, _A + "ProcurementProject"), _B + "Name", languageID="FRA")) for lot in nodes
    )
    titles: dict[str, list[Row]] = {}
    single_issue = None
    if technical:
        project = _one(notice, _A + "ProcurementProject")
        if _children(project, _B + "Note"):
            raise ValueError(_BAD)
        project_id = _value(project, _B + "ID")
        _, context = _stable_text(project)
        if len(nodes) == 1:
            lots, contrasts, single_issue = _single_lot(notice, project, nodes[0], published, selector)
        else:
            lots, contrasts = _technical_lots(nodes, selector)
    else:
        lots, titles, contrasts = _lots(notice, selector, daily_project)
    locations = {"procedure": _BASE + "/ContractFolderID", "revision": _BASE + "/ID",
                 "version": _BASE + "/VersionID", "idweb": _REF + "/IDWEB",
                 "published": "/ann/GESTION/INDEXATION/DATE_PUBLICATION"}
    result: dict[str, Any] = {"procedure": procedure, "revision": revision, "idweb": web, "published": published,
                              "locations": locations, "lots": lots, "contrasts": contrasts, "claims": []}
    if daily_project is not None:
        # The project-internal ID is the stable daily identity. The human note often
        # describes changing deadline or visit text and is not a non-deadline identity field.
        result["daily_context"] = hashlib.sha256(daily_project.encode()).hexdigest()
    if technical:
        result["technical_context"] = hashlib.sha256((project_id + "\0" + context).encode()).hexdigest()
    if single_issue is not None:
        result["single_issue"] = single_issue
        locations["single_issue"] = _BASE + "/IssueDate"
    if _children(extension, _AC + "Changes") or _children(ref, "ANNONCE_ANTERIEUR"):
        changes = _one(extension, _AC + "Changes")
        parent = _value(changes, _BC + "ChangedNoticeIdentifier").lower()
        previous_nodes = _children(ref, "ANNONCE_ANTERIEUR")
        if not previous_nodes:
            raise ValueError(_BAD)
        previous_ids = [_value(node, "IDWEB") for node in previous_nodes]
        previous = previous_ids[-1]
        reasons = _children(changes, _AC + "ChangeReason")
        if len(reasons) > 1:
            raise ValueError(_BAD)
        reason = reasons[0] if reasons else None
        if reason is not None:
            reason_code = _one(reason, _B + "ReasonCode")
            if (_value(reason, _B + "ReasonCode") != "cor-buy"
                    and reason_code.get("listName") != "change-corrig-justification"):
                raise ValueError(_BAD)
        if (not (re.fullmatch(_ID + "-[0-9]{2}", parent)
                        or re.fullmatch(r"[0-9]{6}-[0-9]{4}", parent))
                or any(not re.fullmatch("[0-9]{2}-[0-9]{1,8}", item) or item == web for item in previous_ids)
                or len(set(previous_ids)) != len(previous_ids)):
            raise ValueError(_BAD)
        locations["parent"] = _CHANGE_PATH + "/ChangedNoticeIdentifier"
        locations["parent_idweb"] = _REF + "/ANNONCE_ANTERIEUR/IDWEB"
        if single_issue is not None:
            if reason is None:
                raise ValueError(_BAD)
            claims = [_single_claim(changes, reason, lots, contrasts[0], single_issue)]
        elif technical:
            if reason is None:
                raise ValueError(_BAD)
            claims = [_whole_claim(changes, reason, lots)]
        elif daily_project is not None:
            claims = _daily_claims(daily_project, changes, reason, lots, contrasts)
        else:
            if reason is None or len(changes) != 2 or len(reason) != 1:
                raise ValueError(_BAD)
            note = _value(_one(notice, _A + "ProcurementProject"), _B + "Note", languageID="FRA")
            claims = _extension_claims(note, titles, lots)
        result.update(parent=parent, parent_idweb=previous, claims=claims)
        if len(previous_ids) > 1:
            result["wrapper_history"] = previous_ids
    return result
