"""Realistic DILA daily eForms shape and generic change-list regression; synthetic and offline."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from omnicrawler.core.models import CrawlRequest
from omnicrawler.extraction.dila_eforms import parse_dila_notice
from omnicrawler.services.tender_lookup import lookup_tenders
from omnicrawler.services.tender_review import review_tenders


def _lot(key: str, title: str, day: int, *, internal_id: str | None = None,
         question: bool = False) -> str:
    internal = f"<b:ID>{internal_id}</b:ID>" if internal_id is not None else ""
    qa = ("""<a:AdditionalInformationRequestPeriod>
    <b:EndDate>2031-07-10+02:00</b:EndDate><b:EndTime>12:00:00+02:00</b:EndTime>
    </a:AdditionalInformationRequestPeriod>""" if question else "")
    return f"""<a:ProcurementProjectLot><b:ID schemeName="Lot">{key}</b:ID>
    <a:TenderingProcess>{qa}<a:TenderSubmissionDeadlinePeriod>
    <b:EndDate>2031-07-{day:02d}+02:00</b:EndDate><b:EndTime>14:00:00+02:00</b:EndTime>
    </a:TenderSubmissionDeadlinePeriod></a:TenderingProcess>
    <a:ProcurementProject>{internal}<b:Name languageID="FRA">{title}</b:Name></a:ProcurementProject>
    </a:ProcurementProjectLot>"""


def _xml(*, correction: bool, deadline_days: tuple[int, int] = (20, 20),
         sections: tuple[str, ...] = (), idweb: str = "31-101", published: str = "2031-07-01",
         sdk: str = "eforms-sdk-1.13", internal_ids: bool = False, question: bool = False,
         reason_code: str = "cor-buy", reason_list_name: bool = True, omit_reason: bool = False) -> bytes:
    notice_id = "11111111-1111-1111-1111-111111111111" if not correction else "33333333-3333-3333-3333-333333333333"
    changes = ""
    previous = ""
    if correction:
        change_nodes = "".join(
            f"""<c:Change><d:ChangeDescription languageID="FRA">Conditions du marché public
            Date limite de réception des offres : 22/07/2031 à 14h00</d:ChangeDescription>
            <c:ChangedSection><d:ChangedSectionIdentifier>{key}</d:ChangedSectionIdentifier></c:ChangedSection></c:Change>"""
            for key in sections)
        reason_attr = ' listName="change-corrig-justification"' if reason_list_name else ""
        reason = ("" if omit_reason else f"""<c:ChangeReason><b:ReasonCode{reason_attr}>{reason_code}</b:ReasonCode>
        <d:ReasonDescription languageID="FRA">Date limite de remise des plis : 22 juillet 2031 14h00</d:ReasonDescription>
        </c:ChangeReason>""")
        changes = f"""<c:Changes><d:ChangedNoticeIdentifier>823377-2031</d:ChangedNoticeIdentifier>
        {change_nodes}{reason}</c:Changes>"""
        previous = "<ANNONCE_ANTERIEUR><IDWEB>31-101</IDWEB></ANNONCE_ANTERIEUR>"
    return f"""<o:ann xmlns:o="http://boamp.journal-officiel.gouv.fr/XML/3.2.5"
    xmlns:b="urn:boamp:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
    xmlns:a="urn:boamp:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
    xmlns:x="urn:boamp:names:specification:ubl:schema:xsd:CommonExtensionComponents-2"
    xmlns:e="http://data.europa.eu/p27/eforms-ubl-extensions/1"
    xmlns:c="http://data.europa.eu/p27/eforms-ubl-extension-aggregate-components/1"
    xmlns:d="http://data.europa.eu/p27/eforms-ubl-extension-basic-components/1">
    <DONNEES><EFORMS><ContractNotice>
    <x:UBLExtensions><x:UBLExtension><x:ExtensionContent><e:EformsExtension>
    {changes}<c:NoticeSubType><b:SubTypeCode listName="notice-subtype">16</b:SubTypeCode></c:NoticeSubType>
    </e:EformsExtension></x:ExtensionContent></x:UBLExtension></x:UBLExtensions>
    <b:UBLVersionID>2.3</b:UBLVersionID><b:CustomizationID>{sdk}</b:CustomizationID>
    <b:ID schemeName="notice-id">{notice_id}</b:ID>
    <b:ContractFolderID>22222222-2222-2222-2222-222222222222</b:ContractFolderID>
    <b:VersionID>01</b:VersionID><b:NoticeLanguageCode>FRA</b:NoticeLanguageCode>
    <a:ProcurementProject><b:ID>26S0140</b:ID><b:Name languageID="FRA">Travaux</b:Name>
    <b:Description languageID="FRA">Travaux</b:Description></a:ProcurementProject>
    {_lot("LOT-0001", "Gros oeuvre", deadline_days[0],
          internal_id="Lot 1" if internal_ids else None, question=question)}
    {_lot("LOT-0002", "Charpente", deadline_days[1],
          internal_id="Lot 2" if internal_ids else None, question=question)}</ContractNotice></EFORMS></DONNEES>
    <GESTION><REFERENCE><IDWEB>{idweb}</IDWEB>{previous}</REFERENCE>
    <INDEXATION><DATE_PUBLICATION>{published}</DATE_PUBLICATION></INDEXATION></GESTION></o:ann>""".encode()


def _url(idweb: str, published: str) -> str:
    return f"https://echanges.dila.gouv.fr/OPENDATA/BOAMP/{published[:4]}/{published[5:7]}/{published[8:10]}/{idweb}.xml"


def _review(tmp_path: Path, *, deadlines=(20, 20), sections=("LOT-0002",), **options) -> dict:
    first = _xml(correction=False, deadline_days=(20, 20), idweb="31-101", published="2031-07-01", **options)
    second = _xml(correction=True, deadline_days=deadlines, sections=sections, idweb="31-102",
                  published="2031-07-02", **options)
    (tmp_path / "31-101.xml").write_bytes(first)
    (tmp_path / "31-102.xml").write_bytes(second)
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"notices": [
        {"file": "31-101.xml", "source": _url("31-101", "2031-07-01")},
        {"file": "31-102.xml", "source": _url("31-102", "2031-07-02")}],
        "rule": {"selector": "time.reception-des-offres"}}), encoding="utf8")
    return review_tenders(job)


def test_real_shape_without_project_note_or_opening_events_parses_both_lots() -> None:
    result = parse_dila_notice(_xml(correction=False), "time.reception-des-offres", _url("31-101", "2031-07-01"))
    assert set(result["lots"]) == {"LOT-0001", "LOT-0002"}
    assert result["contrasts"] == []
    assert result["lots"]["LOT-0001"]["wall_deadline"] == "2031-07-20T14:00:00"


def test_real_shape_still_rejects_lot_number_inside_a_business_title() -> None:
    xml = _xml(correction=False).replace(b"Gros oeuvre", b"Lot 2 Gros oeuvre", 1)
    with pytest.raises(ValueError):
        parse_dila_notice(xml, "time.reception-des-offres", _url("31-101", "2031-07-01"))


def test_business_title_lot_number_must_match_the_structural_lot() -> None:
    good = _xml(correction=False).replace(b"Gros oeuvre", "Lot n°1 - Gros oeuvre".encode(), 1)
    result = parse_dila_notice(good, "time.reception-des-offres", _url("31-101", "2031-07-01"))
    assert "LOT-0001" in result["lots"]
    bad = good.replace("Lot n°1".encode(), "Lot n°2".encode(), 1)
    with pytest.raises(ValueError):
        parse_dila_notice(bad, "time.reception-des-offres", _url("31-101", "2031-07-01"))


def test_generic_correction_without_a_reason_keeps_true_no_change(tmp_path) -> None:
    report = _review(tmp_path, deadlines=(20, 20), sections=("PROCEDURE",), omit_reason=True)
    assert report["status"] == "no_selected_changes" and report["issues"] == []
    claim = report["notices"][1]["claims"][0]
    assert claim["non_lot_scope"] is True and claim["scope_locators"] == []


def test_generic_change_section_scope_selects_one_real_lot(tmp_path) -> None:
    report = _review(tmp_path, deadlines=(20, 22), sections=("LOT-0002",))
    assert report["status"] == "ready_for_review"
    assert report["issues"] == [] and report["affected_lots"] == ["LOT-0002"]
    after = report["notices"][1]
    assert after["parent"] == "823377-2031" and after["parent_idweb"] == "31-101"
    assert after["claims"][0]["declared_lots"] == ["LOT-0002"]
    assert after["claims"][0]["section_locator"].endswith("/Change[1]/ChangedSection/ChangedSectionIdentifier")


def test_generic_non_lot_change_is_real_no_change_for_deadlines(tmp_path) -> None:
    report = _review(tmp_path, deadlines=(20, 20), sections=("PROCEDURE",))
    assert report["status"] == "no_selected_changes" and report["issues"] == []
    claim, = report["notices"][1]["claims"]
    assert claim["non_lot_scope"] is True and claim["declared_lots"] == []
    assert report["affected_lots"] == []


def test_procedure_scope_deadline_change_is_derived_from_lot_table(tmp_path) -> None:
    report = _review(tmp_path, deadlines=(20, 22), sections=("PROCEDURE",))
    assert report["status"] == "ready_for_review" and report["issues"] == []
    assert report["affected_lots"] == ["LOT-0002"]
    assert report["notices"][1]["claims"][0]["non_lot_scope"] is True


def test_sdk_1_14_text_lot_ids_question_period_and_update_add_are_read(tmp_path) -> None:
    report = _review(tmp_path, deadlines=(20, 22), sections=("PROCEDURE",),
                     sdk="eforms-sdk-1.14", internal_ids=True, question=True,
                     reason_code="update-add")
    assert report["status"] == "ready_for_review" and report["issues"] == []
    assert report["affected_lots"] == ["LOT-0002"]
    first = report["notices"][0]
    assert "internal_sha256" in first["lots"]["LOT-0001"]
    assert len(first["contrasts"]) == 2
    assert all(row["label"].startswith("Date limite de demande") for row in first["contrasts"])


def test_generic_scope_cannot_mislable_a_changed_lot(tmp_path) -> None:
    report = _review(tmp_path, deadlines=(20, 22), sections=("LOT-0001",))
    assert report["status"] == "needs_review" and "confirm_sha256" not in report
    assert report["issues"][0]["reason"] == "deadline_claim_conflicts_with_table"


def test_lookup_true_no_change_successor_is_no_match_not_a_conflict(tmp_path) -> None:
    first = _xml(correction=False, deadline_days=(20, 20), idweb="31-101", published="2031-07-01")
    second = _xml(correction=True, deadline_days=(20, 20), sections=("PROCEDURE",),
                  idweb="31-102", published="2031-07-02")
    raw = tmp_path / "raw"
    raw.mkdir()
    receipts = []
    for name, data, url in (
            ("31-101.xml", first, _url("31-101", "2031-07-01")),
            ("31-102.xml", second, _url("31-102", "2031-07-02"))):
        (raw / name).write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        fingerprint = CrawlRequest(url).fingerprint
        (raw / f"{fingerprint}_{sha[:12]}.xml").write_bytes(data)
        receipts.append({"url": url, "final_url": url, "request_fingerprint": fingerprint,
                         "status_code": 200, "content_type": "text/xml", "size_bytes": len(data),
                         "content_sha256": sha})
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"version": 1, "complete": True, "receipts": receipts}), encoding="utf8")
    result = lookup_tenders(str(index), original="31-101", lot="LOT-0002",
                            index_sha256=hashlib.sha256(index.read_bytes()).hexdigest())
    assert result["status"] == "no_match_in_index" and result.get("reason") is None
    assert result["candidates"] == [] and result["original"]["slot"] == 1
