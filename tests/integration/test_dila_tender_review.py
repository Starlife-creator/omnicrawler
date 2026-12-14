"""Offline DILA shape fixtures, not redistributed public notices."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.services.tender_review import review_tenders

_PROC = "00112233-4567-89ab-cdef-0123456789ab"
_IDS = ("12345678-1111-2222-3333-0123456789ab", "87654321-1111-2222-3333-0123456789ab")
_BASE = "https://echanges.dila.gouv.fr/OPENDATA/BOAMP/FluxHistorique/Boamp_v240/2031/07/"
_NOTE = "Report de la date limite de remise des offres pour le lot n°2 uniquement."


def _lot(i: int, day: int) -> str:
    title = f"Lot n°{i}" if i != 3 else "Lot 3"
    return f"""<a:ProcurementProjectLot><b:ID schemeName="Lot">LOT-{i:04d}</b:ID>
    <a:ProcurementProject><b:Name languageID="FRA">{title} : Exemple</b:Name></a:ProcurementProject>
    <a:TenderingProcess><a:TenderSubmissionDeadlinePeriod>
      <b:EndDate>2031-07-{day}+02:00</b:EndDate><b:EndTime>14:00:00+02:00</b:EndTime>
    </a:TenderSubmissionDeadlinePeriod>
    <a:AdditionalInformationRequestPeriod><b:EndDate>2031-07-12+02:00</b:EndDate>
      <b:EndTime>14:00:00+02:00</b:EndTime></a:AdditionalInformationRequestPeriod>
    <a:OpenTenderEvent><b:Description>{_NOTE.replace("n°2", "n°1")}</b:Description></a:OpenTenderEvent>
    </a:TenderingProcess></a:ProcurementProjectLot>"""


def _xml(i: int) -> str:
    changes = f"""<c:Changes><d:ChangedNoticeIdentifier>{_IDS[0]}-01</d:ChangedNoticeIdentifier>
    <c:ChangeReason><b:ReasonCode>cor-buy</b:ReasonCode></c:ChangeReason></c:Changes>""" if i else ""
    previous = "<ANNONCE_ANTERIEUR><IDWEB>31-101</IDWEB></ANNONCE_ANTERIEUR>" if i else ""
    note = f'<b:Note languageID="FRA">{_NOTE}</b:Note>' if i else ""
    return f"""<o:ann xmlns:o="http://boamp.journal-officiel.gouv.fr/XML/3.2.5"
    xmlns:b="urn:boamp:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
    xmlns:a="urn:boamp:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
    xmlns:x="urn:boamp:names:specification:ubl:schema:xsd:CommonExtensionComponents-2"
    xmlns:e="http://data.europa.eu/p27/eforms-ubl-extensions/1"
    xmlns:c="http://data.europa.eu/p27/eforms-ubl-extension-aggregate-components/1"
    xmlns:d="http://data.europa.eu/p27/eforms-ubl-extension-basic-components/1">
    <DONNEES><EFORMS><ContractNotice>
    <x:UBLExtensions><x:UBLExtension><x:ExtensionContent><e:EformsExtension>{changes}</e:EformsExtension>
    </x:ExtensionContent></x:UBLExtension></x:UBLExtensions>
    <b:UBLVersionID>2.3</b:UBLVersionID><b:CustomizationID>eforms-sdk-1.13</b:CustomizationID>
    <b:ID schemeName="notice-id">{_IDS[i]}</b:ID><b:VersionID>01</b:VersionID>
    <b:ContractFolderID>{_PROC}</b:ContractFolderID><b:NoticeLanguageCode>FRA</b:NoticeLanguageCode>
    <a:ProcurementProject>{note}</a:ProcurementProject>
    {_lot(1, 20)}{_lot(2, 22 if i else 20)}{_lot(3, 20)}
    </ContractNotice></EFORMS></DONNEES>
    <GESTION><REFERENCE><IDWEB>31-10{i+1}</IDWEB>{previous}</REFERENCE>
    <INDEXATION><DATE_PUBLICATION>2031-07-0{i+1}</DATE_PUBLICATION></INDEXATION></GESTION>
    <HTML><![CDATA[<!DOCTYPE html><html>LOT-0001 01/01/1999</html>]]></HTML></o:ann>"""


def _task(root: Path, edit=None, *, selector="time.reception-des-offres", lots=None):
    entries = []
    for i in range(2):
        name = f"31-10{i+1}.xml"
        xml = _xml(i)
        if i and edit:
            changed = edit(xml)
            assert changed != xml
            xml = changed
        (root / name).write_bytes(xml.encode())
        entries.append({"file": name, "source": f"{_BASE}0{i+1}/{name}"})
    body = {"notices": entries, "rule": {"selector": selector}}
    if lots:
        body["lots"] = lots
    path = root / "job.json"
    path.write_text(json.dumps(body), encoding="utf8")
    return path


def test_dila_actual_cli_original_materials_selection_and_replay(tmp_path, capsys):
    task = _task(tmp_path)
    dest = tmp_path / "released.json"
    cmd = ["delivery", "tender-review", str(task)]
    main(cmd)
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "ready_for_review" and report["affected_lots"] == ["LOT-0002"]
    assert report["source_identity_authenticated"] is False
    correction = report["notices"][1]
    assert correction["claims"][0]["declared_lots"] == ["LOT-0002"]
    assert correction["parent"] == _IDS[0] + "-01"
    lot = correction["lots"]["LOT-0002"]
    assert (lot["raw_date"], lot["raw_time"], lot["offset"]) == ("2031-07-22+02:00", "14:00:00+02:00", "+02:00")
    assert lot["date_locator"].endswith("/EndDate") and lot["time_locator"].endswith("/EndTime")
    assert lot["wall_deadline"] == "2031-07-22T14:00:00" and len(correction["contrasts"]) == 3
    main([*cmd, "--confirm", report["confirm_sha256"], "--with-baseline", "--output", str(dest)])
    receipt = json.loads(capsys.readouterr().out)
    data = dest.read_bytes()
    assert receipt["sha256"] == hashlib.sha256(data).hexdigest()
    records = [r["fields"]["wall_deadline"] for r in json.loads(data)["records"]]
    for row, index in zip(records, (0, 1, 0), strict=True):
        name = f"31-10{index+1}.xml"
        assert row["sha256"] == hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        assert row["revision"] == _IDS[index] + "-01" and row["source"] == f"{_BASE}0{index+1}/{name}"
        assert "TenderSubmissionDeadlinePeriod" in row["locator"]
    followup = review_tenders(task, previous_input=task, previous_sha256=receipt["sha256"])
    assert followup["status"] == "no_selected_changes" and "confirm_sha256" not in followup
    assert dest.read_bytes() == data


@pytest.mark.parametrize(("old", "new"), [
    ("<b:EndTime>14:00:00+02:00</b:EndTime>", ""),
    ("14:00:00+02:00", "14:00:00+01:00"),
    ("2031-07-20+02:00", "2031-02-29+02:00"),
    ("<b:EndDate>", "<b:EndDate>2031-07-25+02:00</b:EndDate><b:EndDate>"),
    ("LOT-0003", "LOT-0001"), ("Lot 3 :", "Lot n°2 :"), ("lot n°2 uniquement", "lot n°1 uniquement"),
    ("lot n°2 uniquement", "lot n°2 ou n°3"), ("31-101", "31-199"), ("31-102", "31-198"),
    (_IDS[0], _IDS[1]), (_PROC, _IDS[0]),
    ("<c:Changes>", "<c:Changes><c:Change/>"), ("<c:Changes>", "<c:Changes><d:ChangedNoticeIdentifier/>"),
    ("<DONNEES>", '<DONNEES xmlns="urn:other">'), ("<o:ann ", "<!DOCTYPE ann><o:ann "),
    ("CommonBasicComponents-2", "ForeignComponents-2"),
])
def test_bad_material_fails_before_selection_and_retains_existing_file(tmp_path, old, new):
    task = _task(tmp_path, lambda xml: xml.replace(old, new, 1), lots=["LOT-0002"])
    report = review_tenders(task)
    assert report["status"] == "needs_review" and "confirm_sha256" not in report
    output = tmp_path / "previous.json"
    output.write_bytes(b"preserve")
    with pytest.raises(ValueError):
        review_tenders(task, confirm="0" * 64, with_baseline=True, output=output)
    assert output.read_bytes() == b"preserve"


def test_dila_rule_cannot_select_other_dates_or_assume_first_match(tmp_path):
    assert review_tenders(_task(tmp_path, selector="time"))["status"] == "needs_review"
    other = review_tenders(_task(tmp_path, selector="time.demande-dinformations-complementaires"))
    assert other["status"] == "needs_review" and "命中了其他日期" in other["issues"][0]["detail"]
    assert review_tenders(_task(tmp_path, lots=["LOT-0003"]))["status"] == "no_selected_changes"


@pytest.mark.parametrize("chain", ["unique", "duplicate", "cycle"])
def test_dila_web_identity_must_agree_across_the_entire_chain(tmp_path, chain):
    path = _task(tmp_path)
    spec = json.loads(path.read_bytes())
    third = "00abcdef-1111-2222-3333-0123456789ab"
    web = "31-103" if chain == "unique" else "31-101"
    file = tmp_path / "third.xml"
    xml = (_xml(1).replace(_IDS[1], third).replace(_IDS[0], _IDS[1])
           .replace("<IDWEB>31-102", f"<IDWEB>{web}", 1)
           .replace("<ANNONCE_ANTERIEUR><IDWEB>31-101", "<ANNONCE_ANTERIEUR><IDWEB>31-102")
           .replace("2031-07-02", "2031-07-03").replace("2031-07-22", "2031-07-24"))
    file.write_bytes(xml.encode())
    spec["notices"].append({"file": file.name, "source": f"{_BASE}03/{web}.xml"})
    if chain == "cycle":
        spec["notices"].pop(0)
    path.write_text(json.dumps(spec), encoding="utf8")
    result = review_tenders(path)
    if chain == "unique":
        assert result["status"] == "ready_for_review" and len(result["changes"]) == 2
    else:
        assert result["status"] == "needs_review" and "confirm_sha256" not in result


@pytest.mark.parametrize("note", [
    "Annulation du report de la date limite de remise des offres pour le lot n°2 uniquement.",
    "Si nécessaire : " + _NOTE,
    _NOTE + " Ce report est annulé.",
])
def test_dila_withdrawn_or_hypothetical_change_is_not_an_instruction(tmp_path, note):
    task = _task(tmp_path, lambda xml: xml.replace(_NOTE, note, 1))
    report = review_tenders(task)
    assert report["status"] == "needs_review" and "confirm_sha256" not in report


@pytest.mark.parametrize(("old", "new"), [
    ("Lot n°2 :", "Lot n°2 : Lot n°3 :"),
    ("2031-07-22", "2031-07-18"),
    (_NOTE, "La date limite de remise des offres n’est pas reportée pour le lot n°2 uniquement."),
    (_NOTE, _NOTE + " La date limite de remise des offres est reportée au 23 juillet 2031, à 14 h00"),
])
def test_dila_cannot_contradict_the_title_or_extension(tmp_path, old, new):
    path = _task(tmp_path, lambda xml: xml.replace(old, new, 1))
    result = review_tenders(path)
    assert result["status"] == "needs_review" and "confirm_sha256" not in result


@pytest.mark.parametrize(("scope", "expected"), [
    ("pour tous les lots", "ready_for_review"),
    ("pour tous les lots sauf le deuxième", "needs_review"),
])
def test_dila_all_lots_does_not_authorize_an_exception(tmp_path, scope, expected):
    task = _task(tmp_path, lambda xml: xml.replace("pour le lot n°2 uniquement", scope, 1)
                 .replace("2031-07-20", "2031-07-22"), lots=["LOT-0002"])
    assert review_tenders(task)["status"] == expected


def test_dila_note_explicit_clock_agrees_with_the_new_table(tmp_path):
    note = _NOTE + " Précision. La date limite de remise des offres est reportée au 22 juillet 2031, à 14 h00"
    task = _task(tmp_path, lambda xml: xml.replace(_NOTE, note, 1))
    assert review_tenders(task)["status"] == "ready_for_review"


@pytest.mark.parametrize("suffix", [" et 3", " / 3", " - 3"])
def test_dila_ambiguous_business_title_cannot_name_multiple_lots(tmp_path, suffix):
    path = _task(tmp_path, lambda xml: xml.replace("Lot n°2 :", f"Lot n°2{suffix} :", 1))
    result = review_tenders(path)
    assert result["status"] == "needs_review" and "confirm_sha256" not in result
