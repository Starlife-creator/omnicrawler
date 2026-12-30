"""Synthetic EU TED UBL eForms fixtures; not redistributed public notices."""
from __future__ import annotations

import json
from pathlib import Path

from omnicrawler.services.tender_review import review_tenders

_PROC = "aabbccdd-1111-2222-3333-0123456789ab"
_IDS = ("12345678-1111-2222-3333-0123456789ab", "87654321-1111-2222-3333-0123456789ab")
_PUBS = ("123456-2031", "123457-2031")


def _lot(number: int, day: int) -> str:
    return f"""<cac:ProcurementProjectLot><cbc:ID schemeName="Lot">LOT-{number:04d}</cbc:ID>
    <cac:ProcurementProject><cbc:ID>{number}</cbc:ID><cbc:Name languageID="FRA">Service {number}</cbc:Name>
    <cbc:Description languageID="FRA">Prestation {number}</cbc:Description></cac:ProcurementProject>
    <cac:TenderingProcess><cac:TenderSubmissionDeadlinePeriod>
      <cbc:EndDate>2031-07-{day}+02:00</cbc:EndDate><cbc:EndTime>14:00:00+02:00</cbc:EndTime>
    </cac:TenderSubmissionDeadlinePeriod></cac:TenderingProcess></cac:ProcurementProjectLot>"""


def _xml(i: int) -> str:
    changes = """<efac:Changes><efbc:ChangedNoticeIdentifier>123456-2031</efbc:ChangedNoticeIdentifier>
    <efac:Change><efbc:ChangeDescription languageID="FRA">Le présent avis comporte les modifications suivantes :
    la date limite de remise des offres est prorogée au 22 juillet 2031 à 14h00 ; les visites sont remplacées.</efbc:ChangeDescription>
    <efac:ChangedSection><efbc:ChangedSectionIdentifier>LOT-0001</efbc:ChangedSectionIdentifier></efac:ChangedSection>
    <efac:ChangedSection><efbc:ChangedSectionIdentifier>LOT-0002</efbc:ChangedSectionIdentifier></efac:ChangedSection>
    <efac:ChangedSection><efbc:ChangedSectionIdentifier>PROCEDURE</efbc:ChangedSectionIdentifier></efac:ChangedSection></efac:Change>
    <efac:ChangeReason><cbc:ReasonCode listName="change-corrig-justification">update-add</cbc:ReasonCode></efac:ChangeReason>
    </efac:Changes>""" if i else ""
    return f"""<ContractNotice xmlns="urn:oasis:names:specification:ubl:schema:xsd:ContractNotice-2"
    xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
    xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
    xmlns:ext="urn:oasis:names:specification:ubl:schema:xsd:CommonExtensionComponents-2"
    xmlns:efext="http://data.europa.eu/p27/eforms-ubl-extensions/1"
    xmlns:efac="http://data.europa.eu/p27/eforms-ubl-extension-aggregate-components/1"
    xmlns:efbc="http://data.europa.eu/p27/eforms-ubl-extension-basic-components/1">
    <ext:UBLExtensions><ext:UBLExtension><ext:ExtensionContent><efext:EformsExtension>
    <efac:Publication><efbc:NoticePublicationID>00{_PUBS[i].split('-')[0]}-2031</efbc:NoticePublicationID>
    <efbc:GazetteID>245/2031</efbc:GazetteID><efbc:PublicationDate>2031-07-0{i+1}+02:00</efbc:PublicationDate></efac:Publication>
    {changes}</efext:EformsExtension></ext:ExtensionContent></ext:UBLExtension></ext:UBLExtensions>
    <cbc:UBLVersionID>2.3</cbc:UBLVersionID><cbc:CustomizationID>eforms-sdk-1.13</cbc:CustomizationID>
    <cbc:ID schemeName="notice-id">{_IDS[i]}</cbc:ID><cbc:ContractFolderID>{_PROC}</cbc:ContractFolderID>
    <cbc:IssueDate>2031-07-01+02:00</cbc:IssueDate><cbc:IssueTime>13:45:12+02:00</cbc:IssueTime>
    <cbc:VersionID>01</cbc:VersionID><cbc:NoticeLanguageCode>FRA</cbc:NoticeLanguageCode>
    <cac:ProcurementProject><cbc:ID>TEST</cbc:ID><cbc:Name languageID="FRA">Exemple</cbc:Name>
    <cbc:Description languageID="FRA">Description</cbc:Description></cac:ProcurementProject>
    {_lot(1, 20)}{_lot(2, 22 if i else 20)}</ContractNotice>"""


def _job(root: Path, edit=None):
    entries = []
    for i in range(2):
        xml = _xml(i)
        if i and edit:
            changed = edit(xml)
            assert changed != xml
            xml = changed
        name = f"ted-{i+1}.xml"
        (root / name).write_text(xml, encoding="utf-8")
        entries.append({"file": name, "source": f"https://ted.europa.eu/en/notice/{_PUBS[i]}/xml"})
    path = root / "job.json"
    path.write_text(json.dumps({"notices": entries, "rule": {"selector": "time.reception-des-offres"}}), encoding="utf-8")
    return path


def test_ted_ubl_multisection_generic_narrative_changes_only_structured_lot(tmp_path):
    result = review_tenders(_job(tmp_path))
    assert result["status"] == "ready_for_review" and result["affected_lots"] == ["LOT-0002"]
    assert result["changes"][0]["before"]["value"] == "2031-07-20T14:00:00"
    assert result["changes"][0]["after"]["value"] == "2031-07-22T14:00:00"
    assert result["changes"][0]["after"]["source"].startswith("https://ted.europa.eu/")
    assert result["notices"][1]["claims"][0]["non_lot_scope"] is True


def test_ted_ubl_wrong_predecessor_is_not_accepted(tmp_path):
    result = review_tenders(_job(tmp_path, lambda xml: xml.replace("123456-2031", "999999-2031")))
    assert result["status"] == "needs_review" and "confirm_sha256" not in result


def test_ted_project_internal_id_is_optional_when_project_text_is_stable(tmp_path):
    job = _job(tmp_path)
    spec = json.loads(job.read_text(encoding="utf-8"))
    for item in spec["notices"]:
        path = tmp_path / item["file"]
        xml = path.read_text(encoding="utf-8").replace(
            "<cac:ProcurementProject><cbc:ID>TEST</cbc:ID>", "<cac:ProcurementProject>", 1)
        path.write_text(xml, encoding="utf-8")
    result = review_tenders(job)
    assert result["status"] == "ready_for_review" and result["affected_lots"] == ["LOT-0002"]


def test_ted_non_deadline_single_lot_change_does_not_fake_deadline_conflict(tmp_path):
    def edit(xml: str) -> str:
        old = ("Le présent avis comporte les modifications suivantes :\n"
               "    la date limite de remise des offres est prorogée au 22 juillet 2031 à 14h00 ; les visites sont remplacées.")
        xml = xml.replace(old, "Visite du site obligatoire devenue facultative.")
        start = xml.index("<efac:ChangedSection>")
        end = xml.index("</efac:ChangedSection>", start) + len("</efac:ChangedSection>")
        xml = (xml[:start] + "<efac:ChangedSection><efbc:ChangedSectionIdentifier>LOT-0002"
               "</efbc:ChangedSectionIdentifier></efac:ChangedSection>" + xml[end:])
        return xml.replace("<cbc:EndDate>2031-07-22+02:00</cbc:EndDate>",
                           "<cbc:EndDate>2031-07-20+02:00</cbc:EndDate>")

    result = review_tenders(_job(tmp_path, edit))
    assert result["status"] == "no_selected_changes" and not result["issues"]


def test_ted_project_internal_id_with_spaces_is_accepted(tmp_path):
    job = _job(tmp_path)
    spec = json.loads(job.read_text(encoding="utf-8"))
    for item in spec["notices"]:
        path = tmp_path / item["file"]
        xml = path.read_text(encoding="utf-8").replace(
            "<cac:ProcurementProject><cbc:ID>TEST</cbc:ID>",
            "<cac:ProcurementProject><cbc:ID>TEST 2026</cbc:ID>", 1)
        path.write_text(xml, encoding="utf-8")
    result = review_tenders(job)
    assert result["status"] == "ready_for_review" and result["affected_lots"] == ["LOT-0002"]


def test_ted_opening_at_submission_deadline_is_not_treated_as_earlier(tmp_path):
    job = _job(tmp_path)
    spec = json.loads(job.read_text(encoding="utf-8"))
    for i, item in enumerate(spec["notices"]):
        path = tmp_path / item["file"]
        xml = path.read_text(encoding="utf-8")
        for day in (20, 22 if i else 20):
            xml = xml.replace(
                "</cac:TenderSubmissionDeadlinePeriod></cac:TenderingProcess>",
                "</cac:TenderSubmissionDeadlinePeriod><cac:OpenTenderEvent>"
                f"<cbc:OccurrenceDate>2031-07-{day}+02:00</cbc:OccurrenceDate>"
                "<cbc:OccurrenceTime>14:00:00+02:00</cbc:OccurrenceTime></cac:OpenTenderEvent>"
                "</cac:TenderingProcess>", 1)
        path.write_text(xml, encoding="utf-8")
    result = review_tenders(job)
    assert result["status"] == "ready_for_review" and result["affected_lots"] == ["LOT-0002"]
