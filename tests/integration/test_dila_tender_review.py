"""Offline DILA shape fixtures, not redistributed public notices."""
from __future__ import annotations

import hashlib
import json
import re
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


_DAILY = "https://echanges.dila.gouv.fr/OPENDATA/BOAMP/2031/07/"


def _daily_xml(i):
    change = """<c:Change><d:ChangeDescription languageID="FRA">
    La section 5 concernant le lot n°17 est modifiée.
    La date limite de remise des offres est prolongée au 22 juillet 2031 à 14h00.
    La date d'ouverture des plis est également prolongée au 22 juillet 2031 à 15h00.
    Pour les autres lots, la date limite de remise des offres reste inchangée.
    </d:ChangeDescription>
    <c:ChangedSection><d:ChangedSectionIdentifier>LOT-0049</d:ChangedSectionIdentifier></c:ChangedSection></c:Change>
    <c:ChangeReason><b:ReasonCode listName="change-corrig-justification">cor-buy</b:ReasonCode>
    <d:ReasonDescription languageID="FRA">A la suite de la modification des pièces du DCE concernant uniquement
    le lot n°17, il est nécessaire de décaler la date limite de remise des offres uniquement pour ce lot.
    </d:ReasonDescription></c:ChangeReason>"""
    xml = _xml(i).replace("<c:ChangeReason><b:ReasonCode>cor-buy</b:ReasonCode></c:ChangeReason>", change)
    project = '<b:ID>TEST</b:ID><b:Note languageID="FRA">Informations communes.</b:Note>'
    xml = xml.replace(f'<b:Note languageID="FRA">{_NOTE}</b:Note>', "", 1)
    marker = "<a:ProcurementProject></a:ProcurementProject>"
    xml = xml.replace(marker, f"<a:ProcurementProject>{project}</a:ProcurementProject>")
    selected = []
    for k, number in ((1, 45), (2, 17), (3, 24)):
        day = 22 if k == 2 and i else 20
        lot = _lot(k, day)
        old = lot[lot.index("<a:Additional"):lot.index("</a:TenderingProcess>")]
        name = lot[lot.index("<b:Name"):lot.index("</a:ProcurementProject>")]
        opening = f"""<a:OpenTenderEvent><b:OccurrenceDate>2031-07-{day}+02:00</b:OccurrenceDate>
        <b:OccurrenceTime>15:00:00+02:00</b:OccurrenceTime></a:OpenTenderEvent>"""
        title = f'<b:ID>TEST{number}</b:ID><b:Name languageID="FRA">Matière {k}</b:Name>'
        selected.append(lot.replace(old, opening).replace(name, title).replace("LOT-0002", "LOT-0049"))
    payload = "".join(selected[::-1] if i else selected)
    return xml[:xml.index("<a:ProcurementProjectLot>")] + payload + xml[xml.index("</ContractNotice>"):]


def _daily(tmp_path, edit=None, selector="time.reception-des-offres"):
    job = _task(tmp_path, selector=selector, lots=["LOT-0049"])
    spec = json.loads(job.read_bytes())
    for i, item in enumerate(spec["notices"]):
        name = item["file"]
        item["source"] = f"{_DAILY}0{i+1}/{name}"
        xml = _daily_xml(i)
        if edit and i:
            new = edit(xml)
            assert xml != new
            xml = new
        (tmp_path / name).write_bytes(xml.encode())
    job.write_text(json.dumps(spec), encoding="utf8")
    return job


def test_daily_section_and_explicit_clocks_control_the_real_preview(tmp_path, capsys):
    job = _daily(tmp_path)
    cmd = ["delivery", "tender-review", str(job)]
    main(cmd)
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ready_for_review" and result["affected_lots"] == ["LOT-0049"]
    after = result["notices"][1]
    claim, = after["claims"]
    assert claim["section_locator"].endswith("/ChangedSection/ChangedSectionIdentifier")
    assert claim["declared_lots"] == ["LOT-0049"] and claim["declared_number"] == 17
    assert after["contrasts"][1]["time_locator"].endswith("/OpenTenderEvent/OccurrenceTime")
    out = tmp_path / "daily.json"
    main([*cmd, "--confirm", result["confirm_sha256"], "--with-baseline", "--output", str(out)])
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
    change, = json.loads(out.read_bytes())["changes"]
    assert change["after"]["value"] == "2031-07-22T14:00:00"
    assert change["after"]["source"] == _DAILY + "02/31-102.xml"
    assert change["after"]["sha256"] == hashlib.sha256((tmp_path / "31-102.xml").read_bytes()).hexdigest()
    assert "TenderSubmissionDeadlinePeriod" in change["after"]["locator"]


def _daily_generic_edit(xml: str) -> str:
    """Real eForms shape: one Change lists several touched sections, no explicit lot scope."""
    desc = ('<d:ChangeDescription languageID="FRA">Le présent avis comporte les modifications suivantes : '
            'la date limite de remise des offres est prorogée au 22 juillet 2031 à 14h00 ; '
            'les visites sont remplacées.</d:ChangeDescription>')
    start = xml.index('<d:ChangeDescription languageID="FRA">')
    end = xml.index('</d:ChangeDescription>', start) + len('</d:ChangeDescription>')
    xml = xml[:start] + desc + xml[end:]
    old_section = ('<c:ChangedSection><d:ChangedSectionIdentifier>LOT-0049</d:ChangedSectionIdentifier>'
                   '</c:ChangedSection>')
    sections = ''.join(
        f'<c:ChangedSection><d:ChangedSectionIdentifier>{key}</d:ChangedSectionIdentifier></c:ChangedSection>'
        for key in ('LOT-0049', 'LOT-0001', 'LOT-0003', 'PROCEDURE')
    )
    xml = xml.replace(old_section, sections, 1)
    old_reason = ('A la suite de la modification des pièces du DCE concernant uniquement\n'
                  '    le lot n°17, il est nécessaire de décaler la date limite de remise des offres uniquement pour ce lot.')
    xml = xml.replace(old_reason, 'Modification des pièces du DCE et des visites.', 1)
    xml = xml.replace('Informations communes.',
                      'Informations communes. Date limite de réception des offres : 22/07/2031 14h00.', 1)
    return xml


def test_daily_multisection_unscoped_narrative_uses_structured_lots_and_allows_note_change(tmp_path):
    job = _daily(tmp_path, edit=_daily_generic_edit)
    result = review_tenders(job)
    assert result["status"] == "ready_for_review" and result["affected_lots"] == ["LOT-0049"]
    assert result["notices"][1]["claims"][0]["non_lot_scope"] is True


def test_daily_multisection_narrative_naming_a_lot_stays_review(tmp_path):
    def edit(xml: str) -> str:
        edited = _daily_generic_edit(xml)
        return edited.replace('les visites sont remplacées.',
                              'la date limite est prorogée pour le lot n°17.', 1)

    result = review_tenders(_daily(tmp_path, edit=edit))
    assert result["status"] == "needs_review" and "confirm_sha256" not in result


def test_daily_multisection_non_deadline_narrative_may_name_lots(tmp_path):
    def edit(xml: str) -> str:
        edited = _daily_generic_edit(xml)
        start = edited.index('<d:ChangeDescription languageID="FRA">')
        end = edited.index('</d:ChangeDescription>', start) + len('</d:ChangeDescription>')
        text = ('<d:ChangeDescription languageID="FRA">Actualisation des besoins pour les lots 1 à 3 '
                'uniquement.</d:ChangeDescription>')
        return edited[:start] + text + edited[end:]

    result = review_tenders(_daily(tmp_path, edit=edit))
    assert result["status"] == "ready_for_review" and result["affected_lots"] == ["LOT-0049"]


def test_daily_non_lot_deadline_claim_is_compared_with_structured_lots(tmp_path):
    def edit(xml: str) -> str:
        edited = _daily_generic_edit(xml)
        marker = ''.join(
            f'<c:ChangedSection><d:ChangedSectionIdentifier>{key}</d:ChangedSectionIdentifier>'
            f'</c:ChangedSection>'
            for key in ('LOT-0049', 'LOT-0001', 'LOT-0003', 'PROCEDURE')
        )
        one = ('<c:ChangedSection><d:ChangedSectionIdentifier>PROCEDURE</d:ChangedSectionIdentifier>'
               '</c:ChangedSection>')
        return edited.replace(marker, one, 1)

    result = review_tenders(_daily(tmp_path, edit=edit))
    assert result["status"] == "needs_review" and "confirm_sha256" not in result
    assert any(issue["reason"] == "deadline_claim_conflicts_with_table" for issue in result["issues"])


def test_daily_change_without_description_keeps_structured_lots_authoritative(tmp_path):
    def edit(xml: str) -> str:
        edited = _daily_generic_edit(xml)
        start = edited.index('<d:ChangeDescription languageID="FRA">')
        end = edited.index('</d:ChangeDescription>', start) + len('</d:ChangeDescription>')
        edited = edited[:start] + edited[end:]
        return edited.replace('Modification des pièces du DCE et des visites.',
                              'La date limite de remise des offres est reportée au 22 juillet 2031 à 14h00.', 1)

    result = review_tenders(_daily(tmp_path, edit=edit))
    assert result["status"] == "ready_for_review" and result["affected_lots"] == ["LOT-0049"]


def test_daily_repeated_change_sections_do_not_reject_the_whole_notice(tmp_path):
    def edit(xml: str) -> str:
        edited = _daily_generic_edit(xml)
        start = edited.index('<c:Change>')
        end = edited.index('</c:Change>', start) + len('</c:Change>')
        return edited[:start] + edited[start:end] * 3 + edited[end:]

    result = review_tenders(_daily(tmp_path, edit=edit))
    assert result["status"] == "ready_for_review" and result["affected_lots"] == ["LOT-0049"]


def _daily_no_project_edit(xml: str, i: int) -> str:
    xml = xml.replace('<b:ID>TEST</b:ID><b:Note languageID="FRA">Informations communes.</b:Note>',
                      '<b:Name languageID="FRA">Exemple</b:Name>'
                      '<b:Description languageID="FRA">Description</b:Description>', 1)
    xml = xml.replace('</b:Name></a:ProcurementProject>',
                      '</b:Name><b:Description languageID="FRA">Description</b:Description>'
                      '</a:ProcurementProject>')
    xml = re.sub(r'<b:ID>TEST[0-9]+</b:ID>', '', xml)
    xml = re.sub(r'<a:OpenTenderEvent>.*?</a:OpenTenderEvent>', '', xml, flags=re.S)
    kind = 'INITIAL' if not i else 'RECTIFICATIF'
    kinds = ('<TYPE_AVIS><FAMILLE><JOUE/></FAMILLE><PERIMETRE><DIRECTIVE-24/></PERIMETRE>'
             f'<NATURE><APPEL_OFFRE><STANDARD/></APPEL_OFFRE></NATURE><STATUT><{kind}/></STATUT></TYPE_AVIS>')
    xml = xml.replace(f'<IDWEB>31-10{i+1}</IDWEB>', f'<IDWEB>31-10{i+1}</IDWEB>{kinds}', 1)
    issue = (f'<b:IssueDate>2031-07-0{i+1}+02:00</b:IssueDate>'
             '<b:IssueTime>13:45:12+02:00</b:IssueTime>')
    xml = xml.replace('<b:VersionID>01</b:VersionID>', issue + '<b:VersionID>01</b:VersionID>', 1)
    if i:
        start = xml.index('<c:Changes>')
        end = xml.index('</c:Changes>') + len('</c:Changes>')
        text = ('Au lieu de lire Date limite de réception des offres : 20/07/2031 à 14h00. '
                'Lire Date limite de réception des offres : 22/07/2031 à 14h00.')
        changes = (f'<c:Changes><d:ChangedNoticeIdentifier>{_IDS[0]}-01</d:ChangedNoticeIdentifier>'
                   f'<c:Change><d:ChangeDescription languageID="FRA">{text}</d:ChangeDescription>'
                   '<c:ChangedSection><d:ChangedSectionIdentifier>LOT-0049</d:ChangedSectionIdentifier></c:ChangedSection>'
                   '</c:Change>'
                   f'<c:Change><d:ChangeDescription languageID="FRA">{text}</d:ChangeDescription>'
                   '<c:ChangedSection><d:ChangedSectionIdentifier>LOT-0001</d:ChangedSectionIdentifier></c:ChangedSection>'
                   '</c:Change><c:ChangeReason><b:ReasonCode listName="change-corrig-justification">update-add'
                   '</b:ReasonCode><d:ReasonDescription languageID="FRA">Modification du dossier.'
                   '</d:ReasonDescription></c:ChangeReason></c:Changes>')
        xml = xml[:start] + changes + xml[end:]
    return xml


def test_daily_technical_profile_without_project_id_reaches_semantic_conflict_gate(tmp_path):
    job = _daily(tmp_path)
    spec = json.loads(job.read_bytes())
    for i, item in enumerate(spec["notices"]):
        (tmp_path / item["file"]).write_text(_daily_no_project_edit(_daily_xml(i), i), encoding="utf-8")
    result = review_tenders(job)
    assert result["status"] == "needs_review" and "confirm_sha256" not in result
    assert result["issues"] and all(x["reason"] == "deadline_claim_conflicts_with_table"
                                     and "format_gate" not in x for x in result["issues"])


def _daily_no_project_note(job: Path, text: str) -> None:
    spec = json.loads(job.read_bytes())
    note = f'<b:Note languageID="FRA">{text}</b:Note>'
    for i, item in enumerate(spec["notices"]):
        xml = _daily_no_project_edit(_daily_xml(i), i)
        xml = xml.replace('<b:Name languageID="FRA">Exemple</b:Name>'
                          '<b:Description languageID="FRA">Description</b:Description>',
                          '<b:Name languageID="FRA">Exemple</b:Name>'
                          '<b:Description languageID="FRA">Description</b:Description>' + note, 1)
        (job.parent / item["file"]).write_text(xml, encoding="utf-8")


def test_daily_technical_profile_accepts_non_narrative_project_note(tmp_path):
    job = _daily(tmp_path)
    _daily_no_project_note(job, "Pour l’heure limite, il s’agit de l’heure locale.")
    result = review_tenders(job)
    assert result["status"] == "needs_review" and "confirm_sha256" not in result
    assert result["issues"] and all("format_gate" not in x for x in result["issues"])


def test_daily_technical_profile_rejects_deadline_narrative_in_note(tmp_path):
    job = _daily(tmp_path)
    _daily_no_project_note(job, "La date limite de remise des offres est reportée au 22 juillet 2031.")
    result = review_tenders(job)
    assert result["status"] == "needs_review" and "confirm_sha256" not in result
    assert any(x.get("format_gate") == "daily_project_id_missing" for x in result["issues"])


def _visit_only_change(xml: str) -> str:
    start = xml.index('<d:ChangeDescription languageID="FRA">')
    end = xml.index('</d:ChangeDescription>', start) + len('</d:ChangeDescription>')
    xml = (xml[:start] + '<d:ChangeDescription languageID="FRA">'
           'Visite du site obligatoire devenue facultative.</d:ChangeDescription>' + xml[end:])
    start = xml.index('<d:ReasonDescription languageID="FRA">')
    end = xml.index('</d:ReasonDescription>', start) + len('</d:ReasonDescription>')
    xml = (xml[:start] + '<d:ReasonDescription languageID="FRA">'
           'Visite du site obligatoire devenue facultative.</d:ReasonDescription>' + xml[end:])
    return xml.replace("2031-07-22+02:00", "2031-07-20+02:00")


def test_daily_non_deadline_single_lot_change_does_not_fake_deadline_conflict(tmp_path):
    result = review_tenders(_daily(tmp_path, _visit_only_change))
    assert result["status"] == "no_selected_changes" and not result["issues"]


def test_daily_single_lot_deadline_claim_without_table_change_conflicts(tmp_path):
    def edit(xml: str) -> str:
        edited = _daily_generic_edit(xml).replace("2031-07-22+02:00", "2031-07-20+02:00")
        start = edited.index('<c:ChangedSection>')
        end = edited.index('</c:ChangedSection>', start) + len('</c:ChangedSection>')
        return (edited[:start] + '<c:ChangedSection><d:ChangedSectionIdentifier>LOT-0049'
                '</d:ChangedSectionIdentifier></c:ChangedSection>' + edited[end:])

    result = review_tenders(_daily(tmp_path, edit))
    assert result["status"] == "needs_review" and "confirm_sha256" not in result
    assert any(issue["reason"] == "deadline_claim_conflicts_with_table" for issue in result["issues"])


def test_daily_multisection_deadline_narrative_without_table_change_conflicts(tmp_path):
    def edit(xml: str) -> str:
        return _daily_generic_edit(xml).replace("2031-07-22+02:00", "2031-07-20+02:00")

    result = review_tenders(_daily(tmp_path, edit))
    assert result["status"] == "needs_review" and "confirm_sha256" not in result
    assert any(issue["reason"] == "deadline_claim_conflicts_with_table" for issue in result["issues"])


def test_daily_project_internal_id_with_spaces_is_accepted(tmp_path):
    job = _daily(tmp_path)
    spec = json.loads(job.read_bytes())
    for i, item in enumerate(spec["notices"]):
        xml = _daily_xml(i)
        if i:
            xml = _daily_generic_edit(xml)
        xml = xml.replace("<b:ID>TEST</b:ID>", "<b:ID>TEST 2026</b:ID>", 1)
        (tmp_path / item["file"]).write_text(xml, encoding="utf-8")
    result = review_tenders(job)
    assert result["status"] == "ready_for_review" and result["affected_lots"] == ["LOT-0049"]


def test_daily_opening_at_submission_deadline_is_not_treated_as_earlier(tmp_path):
    job = _daily(tmp_path)
    spec = json.loads(job.read_bytes())
    for i, item in enumerate(spec["notices"]):
        xml = _daily_xml(i)
        if i:
            xml = _daily_generic_edit(xml)
        xml = xml.replace(
            '<b:OccurrenceTime>15:00:00+02:00</b:OccurrenceTime>',
            '<b:OccurrenceTime>14:00:00+02:00</b:OccurrenceTime>')
        (tmp_path / item["file"]).write_text(xml, encoding="utf-8")
    result = review_tenders(job)
    assert result["status"] == "ready_for_review" and result["affected_lots"] == ["LOT-0049"]


@pytest.mark.parametrize(("old", "new"), [
    ("LOT-0049</d:", "LOT-0001</d:"), ("LOT-0049</d:", "LOT-0999</d:"),
    ("<c:ChangedSection>", "<c:ChangedSection/><c:ChangedSection>"), ("<c:Change>", "<c:Change/><c:Change>"),
    ("lot n°17,", "lot n°45,"), ("lot n°17 est", "lot n°45 est"), ("TEST17", "TEST16"),
    ("TEST24", "TEST45"), ("TEST24", "TEST21"), ("Matière 3", "Autre objet"),
    ("à 14h00", "à 15h00"), ("à 15h00", "à 17h00"),
    ("est prolongée", "n’est pas prolongée"), ("remise des offres", "modification des documents"),
    ("reste inchangée", "est également prolongée"), ("Informations communes.", _NOTE),
    ("15:00:00+02:00", "15:00:00+01:00"),
    ("<a:OpenTenderEvent>", "<a:AdditionalInformationRequestPeriod/><a:OpenTenderEvent>"),
    ("<b:OccurrenceDate>", "<b:OccurrenceDate/><b:OccurrenceDate>"),
    ("<b:OccurrenceDate>2031-07-20", "<b:OccurrenceDate>2031-07-21"),
    ("<b:EndDate>2031-07-20", "<b:EndDate>2031-07-21"),
])
def test_daily_cannot_ignore_a_scope_or_clock_conflict_before_selection(tmp_path, old, new):
    job = _daily(tmp_path, lambda xml: xml.replace(old, new, 1))
    result = review_tenders(job)
    assert result["status"] == "needs_review" and "confirm_sha256" not in result


@pytest.mark.parametrize("route", [
    "https://echanges.dila.gouv.fr.example/OPENDATA/BOAMP/2031/07/",
    "https://echanges.dila.gouv.fr/OPENDATA/BOAMP/2031/08/",
    _BASE, _DAILY + "../07/",
])
def test_daily_source_cannot_be_remapped(tmp_path, route):
    job = _daily(tmp_path)
    job.write_bytes(job.read_bytes().replace(_DAILY.encode(), route.encode()))
    assert review_tenders(job)["status"] == "needs_review"


@pytest.mark.parametrize(("replacement", "gate"), [
    ("", "daily_project_id_missing"),
    ("<b:ID>TEST</b:ID><b:ID>OTHER</b:ID>", "daily_project_id_ambiguous"),
])
def test_daily_project_format_gate_stops_delivery_without_calling_it_a_missing_file(tmp_path, capsys,
                                                                                   replacement, gate):
    job = _daily(tmp_path)
    cmd = ["delivery", "tender-review", str(job)]
    main(cmd)
    ready = json.loads(capsys.readouterr().out)
    assert ready["status"] == "ready_for_review"
    old = tmp_path / "prior-reviewed.json"
    main([*cmd, "--confirm", ready["confirm_sha256"], "--with-baseline", "-o", str(old)])
    assert json.loads(capsys.readouterr().out)["sha256"] == hashlib.sha256(old.read_bytes()).hexdigest()
    saved = old.read_bytes(), old.stat().st_mtime_ns
    raw = tmp_path / "31-101.xml"
    absent = raw.read_text(encoding="utf-8").replace("<b:ID>TEST</b:ID>", replacement, 1)
    raw.write_text(absent, encoding="utf-8")
    main(cmd)
    result = json.loads(capsys.readouterr().out)
    issue, = result["issues"]
    assert result["status"] == "needs_review" and "confirm_sha256" not in result
    assert (issue["notice_index"], issue["reason"], issue["format_gate"]) == (0, "dila_format_not_supported", gate)
    assert "ProcurementProject/ID" in issue["detail"]
    assert "OTHER" not in issue["detail"] and "TEST" not in issue["detail"]
    discarded = tmp_path / "not-created.json"
    with pytest.raises(SystemExit) as error:
        main([*cmd, "--confirm", ready["confirm_sha256"], "--with-baseline", "-o", str(discarded)])
    assert error.value.code == 1
    capsys.readouterr()
    assert not discarded.exists() and saved == (old.read_bytes(), old.stat().st_mtime_ns)
    assert raw.read_text(encoding="utf-8") == absent
    raw.unlink()
    main(cmd)
    missing, = json.loads(capsys.readouterr().out)["issues"]
    assert missing["reason"] == "material_unavailable" and "format_gate" not in missing


def test_daily_opening_is_not_a_submission_deadline(tmp_path):
    result = review_tenders(_daily(tmp_path, selector="time.douverture-des-plis"))
    assert result["status"] == "needs_review" and "命中了其他日期" in result["issues"][0]["detail"]
    assert review_tenders(_daily(tmp_path, selector="time"))["status"] == "needs_review"


def _whole_xml(i):
    # The two stable technical IDs intentionally do not encode the internal numbers.
    change = """<c:Change>
    <c:ChangedSection><d:ChangedSectionIdentifier>LOT-0088</d:ChangedSectionIdentifier></c:ChangedSection>
    <c:ChangedSection><d:ChangedSectionIdentifier>LOT-0027</d:ChangedSectionIdentifier></c:ChangedSection>
    </c:Change>
    <c:ChangeReason><b:ReasonCode listName="change-corrig-justification">cor-buy</b:ReasonCode>
    <d:ReasonDescription languageID="FRA">Report date limite de remise des offres</d:ReasonDescription>
    </c:ChangeReason>"""
    xml = _xml(i).replace("<c:ChangeReason><b:ReasonCode>cor-buy</b:ReasonCode></c:ChangeReason>", change)
    heading = """<b:ID>DEMO-4</b:ID><b:Name languageID="FRA">Rénovation</b:Name>
    <b:Description languageID="FRA">Travaux</b:Description>"""
    start = xml.index("<a:ProcurementProject>") + len("<a:ProcurementProject>")
    end = xml.index("</a:ProcurementProject>")
    xml = xml[:start] + heading + xml[end:]
    payload = []
    for k, tech, name in [(7, 88, "Peinture"), (1, 27, "Plomberie")]:
        internal = "" if i and k == 7 else f"<b:ID>{k}</b:ID>"
        qa = "" if i and k == 7 else """<a:AdditionalInformationRequestPeriod>
          <b:EndDate>2031-08-06Z</b:EndDate><b:EndTime>10:03:20.000Z</b:EndTime>
        </a:AdditionalInformationRequestPeriod>"""
        payload.append(f"""<a:ProcurementProjectLot><b:ID schemeName="Lot">LOT-{tech:04d}</b:ID>
        <a:ProcurementProject>{internal}<b:Name languageID="FRA">{name}</b:Name>
        <b:Description languageID="FRA">Phase {k}</b:Description></a:ProcurementProject>
        <a:TenderingProcess><a:TenderSubmissionDeadlinePeriod>
          <b:EndDate>2031-08-{21 if i else 14}Z</b:EndDate><b:EndTime>10:30:00.000Z</b:EndTime>
        </a:TenderSubmissionDeadlinePeriod>{qa}</a:TenderingProcess></a:ProcurementProjectLot>""")
    body = "".join(payload[::-1] if i else payload)
    return xml[:xml.index("<a:ProcurementProjectLot>")] + body + xml[xml.index("</ContractNotice>"):]


def _whole(root, edit=None, selector="time.reception-des-offres", lots=None):
    path = _task(root, selector=selector, lots=lots)
    for i in (0, 1):
        raw = _whole_xml(i)
        if i and edit:
            changed = edit(raw)
            assert changed != raw
            raw = changed
        (root / f"31-10{i+1}.xml").write_bytes(raw.encode())
    return path


def test_full_structural_amendment_uses_technical_keys_not_missing_internal_numbers(tmp_path, capsys):
    job = _whole(tmp_path)
    cmd = ["delivery", "tender-review", str(job)]
    main(cmd)
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ready_for_review" and result["affected_lots"] == ["LOT-0027", "LOT-0088"]
    old, new = result["notices"]
    assert old["lots"]["LOT-0088"]["internal_id"] == "7"
    row = new["lots"]["LOT-0088"]
    assert row["internal_id"] is None and "business_number" not in row
    assert row["raw_date"] == "2031-08-21Z" and row["raw_time"] == "10:30:00.000Z" and row["offset"] == "+00:00"
    assert not row["questions_present"] and not row["opening_present"]
    assert len(old["contrasts"]) == 2 and len(new["contrasts"]) == 1
    assert new["contrasts"][0]["raw_time"] == "10:03:20.000Z"
    assert new["claims"][0]["locator"].endswith("ChangeReason/ReasonDescription")
    assert len(new["claims"][0]["scope_locators"]) == 2
    output = tmp_path / "verified.json"
    main([*cmd, "--confirm", result["confirm_sha256"], "--with-baseline", "--output", str(output)])
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    data = json.loads(output.read_bytes())
    assert len(data["changes"]) == 2
    assert {c["after"]["value"] for c in data["changes"]} == {"2031-08-21T10:30:00"}
    assert all("TenderSubmissionDeadlinePeriod" in c["after"]["locator"] for c in data["changes"])
    assert review_tenders(_whole(tmp_path, lots=["LOT-0027"]))["affected_lots"] == ["LOT-0027"]
    with pytest.raises(ValueError):
        review_tenders(_whole(tmp_path, lots=["7"]))


@pytest.mark.parametrize(("old", "new"), [
    ("<c:Change>", "<c:Change/><c:Change>"),
    ("<c:Change>", "<c:Change><d:ChangeDescription>Other</d:ChangeDescription>"),
    ("<c:Change>", "<c:Change><c:DocumentReference/>"),
    ("LOT-0088</d:", "LOT-0027</d:"), ("LOT-0088</d:", "LOT-0004</d:"),
    ("<c:ChangedSection><d:ChangedSectionIdentifier>LOT-0088</d:ChangedSectionIdentifier></c:ChangedSection>", ""),
    ("<d:ChangedSectionIdentifier>", '<d:ChangedSectionIdentifier xmlns:d="urn:foreign">'),
    ("Report date limite", "Annulation du report de la date limite"),
    ("Report date limite", "Report éventuel de la date limite"),
    ("Report date limite de remise des offres", "Report de la date d’ouverture des plis"),
    ("<b:ID>1</b:ID>", "<b:ID>7</b:ID>"), ("<b:ID>1</b:ID>", "<b:ID>19</b:ID>"),
    ("DEMO-4", "DEMO-5"), ("Peinture", "Plomberie"), ("Phase 7", "Phase modifiée"),
    ("2031-08-21Z", "2031-08-21+01:00"), ("10:30:00.000Z", "10:30:00.001Z"),
    ("10:30:00.000Z", "24:00:00.000Z"), ("10:30:00.000Z", "10:30:00.000"),
    ("2031-08-21Z", "2031-08-14Z"), ("2031-08-21Z", "2031-08-10Z"),
    ("<b:EndTime>10:03:20.000Z</b:EndTime>", ""),
    ("<a:AdditionalInformationRequestPeriod>",
     "<a:AdditionalInformationRequestPeriod/><a:AdditionalInformationRequestPeriod>"),
    ("<a:TenderingProcess>", "<a:TenderingProcess><a:OpenTenderEvent/>"),
])
def test_full_amendment_does_not_bypass_scope_or_precision(tmp_path, old, new):
    path = _whole(tmp_path, lambda xml: xml.replace(old, new, 1), lots=["LOT-0088"])
    report = review_tenders(path)
    assert report["status"] == "needs_review" and "confirm_sha256" not in report


def test_whole_empty_contrast_is_absence_not_selector_permission(tmp_path):
    def no_contrast(xml):
        start = xml.index("<a:AdditionalInformationRequestPeriod>")
        end = xml.index("</a:AdditionalInformationRequestPeriod>") + len("</a:AdditionalInformationRequestPeriod>")
        return xml[:start] + xml[end:]
    assert review_tenders(_whole(tmp_path, no_contrast))["status"] == "ready_for_review"
    assert review_tenders(_whole(tmp_path, no_contrast, selector="time"))["status"] == "needs_review"
    assert review_tenders(_whole(tmp_path, lambda x: x.replace("10:30:00.000Z", "10:30:00+00:00")))[
        "status"
    ] == "ready_for_review"


def _single_xml(i):
    xml = _xml(i)
    reason = """<c:Change>
    <d:ChangeDescription languageID="FRA">Date limite de réception des offres : Au lieu de "26/12/2031 16:20" lire
    "09/01/2032 09:05". RENSEIGNEMENTS COMPLEMENTAIRES EN COURS DE CONSULTATION :
    Au lieu de "20/12/2031 à 14h30" lire "05/01/2032 à 08h15".</d:ChangeDescription>
    <d:ProcurementDocumentsChangeDate>2031-07-02+02:00</d:ProcurementDocumentsChangeDate>
    <d:ProcurementDocumentsChangeIndicator>true</d:ProcurementDocumentsChangeIndicator>
    <c:ChangedSection><d:ChangedSectionIdentifier>LOT-0047</d:ChangedSectionIdentifier></c:ChangedSection>
    </c:Change>
    <c:ChangeReason><b:ReasonCode listName="change-corrig-justification">cor-buy</b:ReasonCode>
    <d:ReasonDescription languageID="FRA">REPORT DE LA DATE LIMITE DE RECEPTION DES OFFRES</d:ReasonDescription>
    </c:ChangeReason>"""
    xml = xml.replace("<c:ChangeReason><b:ReasonCode>cor-buy</b:ReasonCode></c:ChangeReason>", reason)
    day, clock, request = [("2031-12-26", "16:20:00", "20/12/2031 à 14h30"),
                           ("2032-01-09", "09:05:00", "05/01/2032 à 08h15")][i]
    heading = '<b:ID>DEMO42</b:ID><b:Name languageID="FRA">Réseau</b:Name>'
    case = f"""<b:IssueDate>2031-07-0{i+1}+02:00</b:IssueDate>
    <a:ProcurementProject>{heading}<b:Description languageID="FRA">Premier</b:Description></a:ProcurementProject>
    <a:ProcurementProjectLot><b:ID schemeName="Lot">LOT-0047</b:ID>
      <a:ProcurementProject>{heading}<b:Description languageID="FRA">Second</b:Description>
      <b:Note languageID="FRA">Pour obtenir tous les renseignements complémentaires, écrire au service.
        Pour permettre au pouvoir adjudicateur de formuler une réponse en temps utile,
        la demande devra parvenir au plus tard le {request}. Merci.</b:Note></a:ProcurementProject>
      <a:TenderingProcess><a:TenderSubmissionDeadlinePeriod>
        <b:EndDate>{day}+02:00</b:EndDate><b:EndTime>{clock}+02:00</b:EndTime>
      </a:TenderSubmissionDeadlinePeriod></a:TenderingProcess>
    </a:ProcurementProjectLot>"""
    return xml[:xml.index("<a:ProcurementProject>")] + case + xml[xml.index("</ContractNotice>"):]


def _single(root, edit=None, selector="time.reception-des-offres"):
    task = _task(root, selector=selector)
    for i in (0, 1):
        xml = _single_xml(i)
        if i and edit:
            updated = edit(xml)
            assert updated != xml
            xml = updated
        (root / f"31-10{i+1}.xml").write_bytes(xml.encode())
    return task


def test_single_change_keeps_note_question_separate_from_deadline(tmp_path, capsys):
    job = _single(tmp_path)
    args = ["delivery", "tender-review", str(job)]
    main(args)
    preview = json.loads(capsys.readouterr().out)
    assert preview["status"] == "ready_for_review" and preview["affected_lots"] == ["LOT-0047"]
    a, b = preview["notices"]
    for notice, inquiry in [(a, "20/12/2031 à 14h30"), (b, "05/01/2032 à 08h15")]:
        contrast, = notice["contrasts"]
        assert contrast["role"] == "unverified_question_mention" and "wall_deadline" not in contrast
        assert not notice["lots"]["LOT-0047"]["questions_present"]
        assert contrast["raw"] == inquiry and contrast["offset"] == "unknown"
        assert contrast["locator"].endswith("ProcurementProject/Note")
        assert "business_number" not in notice["lots"]["LOT-0047"]
    claim, = b["claims"]
    assert claim["document_change_date"] == "2031-07-02+02:00"
    assert claim["section_locator"].endswith("ChangedSectionIdentifier")
    out = tmp_path / "fresh.json"
    main(args + ["--confirm", preview["confirm_sha256"], "--output", str(out), "--with-baseline"])
    receipt = json.loads(capsys.readouterr().out)
    change, = json.loads(out.read_bytes())["changes"]
    assert change["before"]["value"] == "2031-12-26T16:20:00"
    assert change["after"]["value"] == "2032-01-09T09:05:00"
    assert change["after"]["locator"].endswith("TenderSubmissionDeadlinePeriod")
    assert receipt["sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
    main(args + ["--previous-input", str(job), "--previous-sha256", receipt["sha256"]])
    assert json.loads(capsys.readouterr().out)["status"] == "no_selected_changes"


@pytest.mark.parametrize(("old", "new"), [
    ("LOT-0047</d:", "LOT-0048</d:"),
    ("<c:ChangedSection>", "<c:ChangedSection/><c:ChangedSection>"),
    ("<c:Change>", "<c:Change/><c:Change>"),
    ("<d:ChangeDescription", "<d:ChangeDescription/><d:ChangeDescription"),
    ("26/12/2031", "25/12/2031"), ("09/01/2032", "08/01/2032"),
    ("09/01/2032 09:05", "05/01/2032 08:15"),
    ("20/12/2031 à 14h30", "20/12/2031 à 15h30"),
    ('05/01/2032 à 08h15"', '04/01/2032 à 08h15"'),
    ("05/01/2032 à 08h15. Merci", "06/01/2032 à 08h15. Merci"),
    ("la demande devra", "la livraison devra"),
    ("renseignements complémentaires", "offres complémentaires"),
    ("Merci.", "Merci. Le 06/01/2032 à 08h15."),
    ("Merci.", "Autre mention."),
    ("au service.", "au service. Ne pas considérer :"),
    ("<c:ChangedSection>", "<c:ChangedSection>Annulation"),
    ("Au lieu de", "Ne pas remplacer"), ("REPORT DE", "ANNULATION DU REPORT DE"),
    ("RECEPTION DES OFFRES", "RECEPTION DES QUESTIONS"),
    ("EN COURS DE CONSULTATION", "POUR LE DEPOT DES OFFRES"),
    ("</d:ChangeDescription>", " Sauf mention contraire.</d:ChangeDescription>"),
    ("true</d:Procurement", "false</d:Procurement"),
    ("2031-07-02+02:00</d:", "2031-06-31+02:00</d:"),
    ("2031-07-02+02:00</d:", "2031-07-01+02:00</d:"),
    ("2032-01-09+02:00", "2032-01-09Z"), ("09:05:00+", "09:05:00.010+"),
    ("09:05:00+", "09:05:01+"), ("Second", "Altéré"), ("DEMO42", "DEMO43"),
    ('<b:ID>DEMO42</b:ID>', '<b:ID>DEMO42</b:ID><b:ID>DEMO42</b:ID>'),
    ("</a:TenderingProcess>", "<a:AdditionalInformationRequestPeriod/></a:TenderingProcess>"),
])
def test_single_notice_refuses_unproved_pair(tmp_path, old, new):
    task = _single(tmp_path, lambda s: s.replace(old, new))
    report = review_tenders(task)
    assert report["status"] == "needs_review" and "confirm_sha256" not in report


def test_single_utc_evidence_distinct_from_unzoned_questions(tmp_path):
    task = _single(tmp_path)
    for i in (1, 2):
        path = tmp_path / f"31-10{i}.xml"
        raw = path.read_bytes().replace(b"+02:00", b"Z").replace(b":00Z</b:EndTime>", b":00.000+00:00</b:EndTime>")
        path.write_bytes(raw)
    preview = review_tenders(task)
    assert preview["status"] == "ready_for_review"
    assert preview["notices"][1]["lots"]["LOT-0047"]["offset"] == "+00:00"
    assert preview["notices"][1]["contrasts"][0]["offset"] == "unknown"
    changed = tmp_path / "31-102.xml"
    changed.write_text(_single_xml(1), encoding="utf8")
    report = review_tenders(task)
    assert report["status"] == "needs_review" and report["issues"][0]["reason"] == "inconsistent_offsets"
    assert "confirm_sha256" not in report


@pytest.mark.parametrize("selector", ["time", "time.demande-d-informations", "time.d-informations-complementaires"])
def test_single_note_is_not_submission(tmp_path, selector):
    report = review_tenders(_single(tmp_path, selector=selector))
    assert report["status"] == "needs_review" and "confirm_sha256" not in report


def _inquiry_context(tmp_path, before, after):
    task = _single(tmp_path)
    for i in (1, 2):
        path = tmp_path / f"31-10{i}.xml"
        raw = path.read_text(encoding="utf8")
        raw = raw.replace("Pour obtenir", before + "Pour obtenir").replace("Merci.", after)
        path.write_text(raw, encoding="utf8")
    return task


_HEADING = "Conditions du marché.\nRENSEIGNEMENTS COMPLEMENTAIRES EN COURS DE CONSULTATION : Cf. article 12 du RC. "
_NEXT = "\nPRESENTATION DES CANDIDATURES : Lettre à fournir."


@pytest.mark.parametrize(("before", "after"), [
    ("", "Ce délai de demande ne s'applique pas à cette consultation."),
    ("", "Ce délai de demande ne s’applique\npas à cette consultation."),
    ("", "Merci. Ne pas tenir compte de cette date."),
    ("", "Merci.\nCONSULTATION : Règle non applicable."),
    ("Disposition suspendue. ", "Merci."),
    (_HEADING + "\n" + _HEADING, _NEXT),
    (_HEADING, "Merci." + _NEXT + "\nDemande de renseignements : délai sans effet."),
    (_HEADING, "Merci." + _NEXT + "\nUne autre échéance concerne ces questions."),
    (_HEADING, "Merci." + _NEXT + "\nHeure de remplacement : 09h05."),
    (_HEADING, "\nPRESENTATION DES CANDIDATURES ET QUESTIONS : autre délai."),
    (_HEADING + "Ceci n'est qu'un exemple. ", _NEXT),
    (_HEADING, "Délai retiré." + _NEXT),
    (_HEADING, "\nEXCLUSION : La date est sans effet." + _NEXT),
    (_HEADING, " Merci. PRESENTATION DES CANDIDATURES : Règle sans effet."),
    (_HEADING, "Les demandes tardives seront examinées. " + _NEXT),
])
def test_identical_note_qualifiers_in_both_versions_still_block(tmp_path, capsys, before, after):
    task = _inquiry_context(tmp_path, before, after)
    main(["delivery", "tender-review", str(task)])
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "needs_review" and "confirm_sha256" not in report


@pytest.mark.parametrize("ending", [
    "", "Merci.", "Les demandes tardives ne seront pas traitées.",
    "Les demandes reçues hors délai ne seront pas prises en compte.",
])
def test_single_positive_inquiry_block_followed_by_another_section(tmp_path, ending):
    task = _inquiry_context(tmp_path, _HEADING, ending + _NEXT)
    assert review_tenders(task)["status"] == "ready_for_review"


def test_stable_question_clause_does_not_authorize_an_unrelated_note_change(tmp_path):
    task = _inquiry_context(tmp_path, _HEADING, "Merci." + _NEXT)
    path = tmp_path / "31-102.xml"
    path.write_text(path.read_text(encoding="utf8").replace("Lettre à fournir", "Pièce à fournir"), encoding="utf8")
    report = review_tenders(task)
    assert report["status"] == "needs_review" and "confirm_sha256" not in report


@pytest.mark.parametrize(("before", "after"), [
    ("Ne pas tenir compte de la date de consultation ci-dessous.\n" + _HEADING, _NEXT),
    (_HEADING, _NEXT + " La date de consultation indiquée ci-dessus est sans effet."),
    (_HEADING, "\nDOCUMENTS À FOURNIR : La date indiquée à la rubrique précédente ne s’applique pas à cette consultation."),
    (_HEADING, _NEXT + " Le rappel ci‐dessus ne concerne pas ce marché."),
    (_HEADING, _NEXT + " L’avis précédent reste seul applicable."),
    (_HEADING, _NEXT + " Le dépôt des offres reste inchangé."),
    (_HEADING, _NEXT + " La section précédente reste applicable."),
    (_HEADING, _NEXT + " Les horaires sont inchangés."),
    (_HEADING, _NEXT + " La règle susmentionnée est une hypothèse."),
    (_HEADING, _NEXT + " La date indiquée au paragraphe\nsupérieur reste valable."),
    (_HEADING, _NEXT + " Tout doit être envoyé avant le 18 octobre."),
    (_HEADING, _NEXT + " La mise au point ci-après ne concerne pas les opérateurs."),
    (_HEADING, _NEXT + " Les dates ci-dessous ne sont pas définitives."),
    (_HEADING, "\nDOCUMENTS À FOURNIR : Cette information est sans effet."),
    ("Le jour calendaire suivant la date limite pour poser des questions est exclu.\n" + _HEADING, _NEXT),
])
def test_same_outside_reference_cannot_qualify_either_clock(tmp_path, capsys, before, after):
    job = _inquiry_context(tmp_path, before, after)
    main(["delivery", "tender-review", str(job)])
    probe = json.loads(capsys.readouterr().out)
    assert probe["status"] == "needs_review" and "confirm_sha256" not in probe


def test_limited_relative_reference_to_question_day_does_not_set_a_deadline(tmp_path):
    before = ("L'acheteur peut apporter, au plus tard le jour calendaire suivant la date limite pour poser "
              "des questions, des modifications au dossier de consultation.\n" + _HEADING)
    job = _inquiry_context(tmp_path, before, "\nPRÉSENTATION DES CANDIDATURES : Cf. article 7 du RC.")
    report = review_tenders(job)
    assert report["status"] == "ready_for_review"
    assert report["notices"][1]["lots"]["LOT-0047"]["wall_deadline"] == "2032-01-09T09:05:00"


@pytest.mark.parametrize(("shape", "action"), [
    ("same_predecessor", "review_separate_branches"),
    ("different_web_predecessor", "verify_predecessor"),
    ("duplicate", "verify_predecessor"),
    ("current_only", None),
])
def test_tender_chain_recovery_guidance_without_selecting_a_branch(tmp_path, capsys, shape, action):
    prior = _task(tmp_path)
    prior_preview = review_tenders(prior)
    old = tmp_path / "accepted.json"
    stored = review_tenders(prior, confirm=prior_preview["confirm_sha256"], with_baseline=True, output=old)
    scope = json.loads(prior.read_bytes())
    if shape == "current_only":
        scope["notices"] = scope["notices"][-1:]
    else:
        later = tmp_path / "private-recovery-source.xml"
        if shape == "duplicate":
            metadata = dict(scope["notices"][-1])
            later.write_bytes((tmp_path / metadata["file"]).read_bytes())
            metadata["file"] = later.name
        else:
            idweb = "31-101" if shape == "same_predecessor" else "31-102"
            later.write_text((_xml(1)
                .replace(_IDS[1], "01234567-8888-9999-0000-0123456789ab")
                .replace("<IDWEB>31-102", "<IDWEB>31-103", 1)
                .replace("<ANNONCE_ANTERIEUR><IDWEB>31-101", f"<ANNONCE_ANTERIEUR><IDWEB>{idweb}")
                .replace("2031-07-02</DATE_PUBLICATION>", "2031-07-03</DATE_PUBLICATION>")
                .replace(_NOTE, _NOTE.replace("n°2", "n°1"), 1)
                .replace(_lot(2, 22), _lot(2, 20)).replace(_lot(1, 20), _lot(1, 24))),
                encoding="utf-8")
            metadata = {"file": later.name, "source": f"{_BASE}03/31-103.xml"}
        scope["notices"].append(metadata)
    pending = tmp_path / "private-recovery-recipe.json"
    pending.write_text(json.dumps(scope), encoding="utf-8")
    command = ["delivery", "tender-review", str(pending), "--previous-input", str(prior),
               "--previous-sha256", stored["sha256"]]
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir() if p.is_file()}
    capsys.readouterr()
    if action:
        main(command)
        preview = json.loads(capsys.readouterr().out)
        assert preview["status"] == "needs_review" and "confirm_sha256" not in preview
        assert "pending_changes" not in preview and preview["published"] is False
        issue, = [issue for issue in preview["issues"] if issue["reason"] == "predecessor_mismatch"]
        assert issue["notice_index"] == 2 and issue["recovery_action"] == action
        assert not any(secret in issue["detail"] for secret in (str(tmp_path), _BASE, "31-103", "private-recovery"))
        if shape == "duplicate":
            assert "duplicate_revision" in {row["reason"] for row in preview["issues"]}
    with pytest.raises(SystemExit) as failed:
        main(["--json", *command, "--confirm", prior_preview["confirm_sha256"], "--with-baseline", "--output", str(old)])
    captured = capsys.readouterr()
    assert failed.value.code == 1 and json.loads(captured.out)["ok"] is False
    error = json.loads(captured.out)["error"]["message"]
    if shape == "same_predecessor":
        assert "第 2、3 件" in error and "两件公告声明同一前件" in error and "无法判定时保留旧交付" in error
    if shape == "different_web_predecessor":
        assert "核对前件公告号" in error
    if shape in ("duplicate", "current_only"):
        assert "两件公告声明同一前件" not in error
    assert not any(secret in captured.out + captured.err for secret in (
        str(tmp_path), _BASE, "31-103.xml", "private-recovery", stored["sha256"]))
    again = review_tenders(prior, previous_input=prior, previous_sha256=stored["sha256"])
    assert again["status"] == "no_selected_changes" and again["pending_changes"] == []
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir() if p.is_file()} == before
