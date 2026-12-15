"""Offline narrow day-profile contracts; IDs, dates and text are synthetic."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.extraction.dila_eforms import parse_dila_notice

from .test_dila_tender_review import _DAILY, _IDS, _lot, _xml

_REVISIONS = (*_IDS, "aabbccdd-1111-2222-3333-0123456789ab")
_KEYS = ("LOT-0088", "LOT-0027")
_BIB = ("31-321", "31-322", "31-101", "31-102")
_CITED_DATES = ("01/06/2031", "13/06/2031", "01/07/2031", "02/07/2031")
_DUE = (20, 22, 25)
_DCE_DATES = ("2031-06-30", "2031-07-01", "2031-07-02")
_LETTERS = ("30 juin 2031", "1 juillet 2031", "2 juillet 2031")
_HISTORY = "31-320"
_REF = '<ANNONCE_ANTERIEUR><IDWEB>{}</IDWEB></ANNONCE_ANTERIEUR>'
_SECTION = "<c:ChangedSection><d:ChangedSectionIdentifier>{}</d:ChangedSectionIdentifier></c:ChangedSection>"


def _day(i: int) -> str:
    base = _xml(0).replace(_IDS[0], _REVISIONS[i]).replace("31-101", f"31-10{i+1}")
    base = base.replace("2031-07-01</DATE_PUBLICATION>", f"2031-07-0{i+1}</DATE_PUBLICATION>")
    date, issue_offset = _DCE_DATES[i], ("+01:00" if i else "+02:00")
    base = base.replace("<b:VersionID>", f"<b:IssueDate>{date}{issue_offset}</b:IssueDate>"
                        f"<b:IssueTime>13:45:12.123{issue_offset}</b:IssueTime><b:VersionID>")
    metadata = "<TYPE_AVIS>" + "".join(f"<{name}><CODE>EX</CODE></{name}>"
                                       for name in ("FAMILLE", "PERIMETRE", "NATURE", "STATUT")) + "</TYPE_AVIS>"
    history = "".join(_REF.format(key) for key in (_HISTORY, *_BIB[:2+i]))
    base = base.replace("</REFERENCE>", f"{metadata}{history}</REFERENCE>")
    citations = [
        f"avis rectificatif {j+1} BOAMP n°{key} et JOUE n°{123400+j}-2031 publiés le {_CITED_DATES[j]}"
        for j, key in enumerate(_BIB[:2+i])
    ]
    note = "cf. Informations complémentaires de l'" + ", ".join(citations[:-1]) + " et " + citations[-1]
    project = (
        '<b:Name languageID="FRA">Exemple transport anonymisé</b:Name>'
        f'<b:Description languageID="FRA">{note}</b:Description>'
        '<b:ProcurementTypeCode listName="contract-nature">services</b:ProcurementTypeCode>'
        f'<b:Note languageID="FRA">{note}</b:Note>'
    )
    base = base.replace("<a:ProcurementProject></a:ProcurementProject>", f"<a:ProcurementProject>{project}</a:ProcurementProject>")
    parent = (_REVISIONS[i-1] if i else "a000bbbb-1111-2222-3333-0123456789ab") + "-01"
    sections = "".join(_SECTION.format(k) for k in _KEYS)
    changes = (
        f"<c:Changes><d:ChangedNoticeIdentifier>{parent}</d:ChangedNoticeIdentifier>"
        '<c:Change><d:ChangeDescription languageID="FRA">La rubrique suivante a été modifiée pour chaque lot : '
        "5.1.12 Date limite de réception des offres.</d:ChangeDescription>"
        f"<d:ProcurementDocumentsChangeDate>{_DCE_DATES[i]}+02:00</d:ProcurementDocumentsChangeDate>"
        f"<d:ProcurementDocumentsChangeIndicator>true</d:ProcurementDocumentsChangeIndicator>{sections}</c:Change>"
        '<c:ChangeReason><b:ReasonCode listName="change-corrig-justification">cor-buy</b:ReasonCode>'
        f'<d:ReasonDescription languageID="FRA">Suite à l’envoi du courrier à tous les candidats du {_LETTERS[i]}, '
        f"la date limite de remise des offres est reportée pour l’ensemble des lots au {_DUE[i]} juillet 2031 "
        "à 14h00 locales.</d:ReasonDescription></c:ChangeReason></c:Changes>"
    )
    base = base.replace("</e:EformsExtension>", changes + "</e:EformsExtension>")
    lots = []
    for k, (key, title) in enumerate(zip(_KEYS, ("Matière Z", "Matière A"), strict=True), 1):
        lot = _lot(k, _DUE[i])
        lot = lot[:lot.index("<a:Additional")] + lot[lot.index("</a:TenderingProcess>"):]
        lot = lot.replace(f"LOT-{k:04d}", key)
        lo, hi = lot.index("<b:Name"), lot.index("</a:ProcurementProject>")
        lot = lot[:lo] + f'<b:Name languageID="FRA">{title}</b:Name><b:Description languageID="FRA">Objet distinct</b:Description>' + lot[hi:]
        lot = lot.replace("<a:TenderingProcess>", "<a:TenderingTerms><b:Note>SYNTHETIC TERMS</b:Note>"
                          "</a:TenderingTerms><a:TenderingProcess>")
        lots.append(lot)
    return (base[:base.index("<a:ProcurementProjectLot>")] + "".join(lots[::-1] if i else lots)
            + base[base.index("</ContractNotice>"):])


def _manifest(root: Path, n: int, *, bound: bool = True) -> Path:
    items = [{"file": f"day-{i}.xml", "source": _DAILY + f"0{i+1}/31-10{i+1}.xml"} for i in range(n)]
    for i, item in enumerate(items):
        (root / item["file"]).write_text(_day(i), encoding="utf-8")
    value = {"notices": items, "rule": {"selector": "time.reception-des-offres"}}
    if bound:
        value["lots"] = list(_KEYS)
    path = root / f"job-{n}.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _view(capsys, recipe: Path, *args: str):
    main(["delivery", "tender-review", str(recipe), *args])
    return json.loads(capsys.readouterr().out)


def _publish(capsys, recipe: Path, output: Path, *args: str):
    preview = _view(capsys, recipe, *args)
    assert preview["status"] == "ready_for_review", preview.get("issues")
    receipt = _view(capsys, recipe, *args, "--confirm", preview["confirm_sha256"], "--with-baseline", "-o", str(output))
    assert receipt["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    return preview, receipt


def test_cumulative_day_cli_preview_confirm_readback_and_zero_duplicate_replay(tmp_path, capsys):
    old_recipe = _manifest(tmp_path, 2)
    old = tmp_path / "prior.json"
    preview, receipt = _publish(capsys, old_recipe, old)
    assert preview["affected_lots"] == sorted(_KEYS)
    assert preview["notices"][0]["project_internal_id"] is None
    assert preview["notices"][1]["parent"] == _IDS[0] + "-01"
    assert "parent_idweb" not in preview["notices"][1]
    assert {row["internal_id"] for row in preview["notices"][1]["lots"].values()} == {None}
    assert preview["source_identity_authenticated"] is False and preview["published"] is False
    claim, = preview["notices"][1]["claims"]
    assert claim["document_change_metadata"]["raw_date"] == "2031-07-01+02:00"
    newer_recipe = _manifest(tmp_path, 3)
    prior_files = [old, old_recipe, tmp_path / "day-0.xml", tmp_path / "day-1.xml"]
    snapshots = [(q.read_bytes(), q.stat().st_mtime_ns) for q in prior_files]
    new = tmp_path / "updated.json"
    args = ("--previous-input", str(old_recipe), "--previous-sha256", receipt["sha256"])
    updated, new_receipt = _publish(capsys, newer_recipe, new, *args)
    assert updated["continuation"]["new_changes"] == len(_KEYS)
    assert {x["key"][1] for x in updated["pending_changes"]} == set(_KEYS)
    stored = json.loads(new.read_bytes())
    for row in stored["records"]:
        recalled = row["fields"]["wall_deadline"]
        assert recalled["value"] == "2031-07-25T14:00:00"
        assert recalled["locator"].endswith("/TenderSubmissionDeadlinePeriod")
        assert recalled["sha256"] == hashlib.sha256((tmp_path / "day-2.xml").read_bytes()).hexdigest()
    replay = _view(capsys, newer_recipe, "--previous-input", str(newer_recipe), "--previous-sha256", new_receipt["sha256"])
    assert replay["status"] == "no_selected_changes" and replay["pending_changes"] == []
    assert "confirm_sha256" not in replay
    assert snapshots == [(q.read_bytes(), q.stat().st_mtime_ns) for q in prior_files]


@pytest.mark.parametrize(("needle", "replacement"), [
    (_IDS[0] + "-01", "f000bbbb-1111-2222-3333-0123456789ab-01"),  # valid-looking eForms wrong
    ("<c:Changes>", '<c:Changes because="scope">'),
    ("<c:Changes>", "<c:Changes>Other material change"),
    ("</c:Changes>", "</c:Changes>New award terms"),
    ("<c:ChangeReason>", "<c:ChangeReason>Price amended"),
    ("</b:ReasonCode>", "</b:ReasonCode>Price amended"),
    ("<d:ChangedNoticeIdentifier>", '<d:ChangedNoticeIdentifier scope="other">'),
    ("</d:ChangedNoticeIdentifier>", "</d:ChangedNoticeIdentifier>Parent overridden"),
    ("</ANNONCE_ANTERIEUR>", "</ANNONCE_ANTERIEUR>other predecessor"),
    ("</b:VersionID>", "</b:VersionID>Price amended"),
    ('schemeName="notice-id"', 'schemeName="notice-id" role="superseded"'),
    ("<b:IssueDate>", '<b:IssueDate role="invalid">'),
    ("</b:IssueTime>", "</b:IssueTime>Changed liquidation terms"),
    ("2031-07-01+01:00", "2099-07-01+01:00"),                      # issuance later than publication
    ("13:45:12.123+01:00", "13:45:12.123+04:00"),                  # incompatible issue offsets
    ("<NATURE><CODE>EX</CODE>", "<NATURE><CODE>DIFFERENT</CODE>"), # wrapper type substitution
    (_REF.format("31-101"), ""),                                   # direct BOAMP predecessor absent
    (_REF.format("31-101"), _REF.format("31-101") * 2),
    (_REF.format("31-101"), _REF.format("31-101") + _REF.format("31-888")),
    (_CITED_DATES[2], "29/06/2031"),                               # wrong cited publication day
    ("et JOUE n°123400-2031", "et JOUE n°456789-2031"),             # old citation changes
    (_SECTION.format(_KEYS[0]), ""),                              # omitted changed scope
    (_SECTION.format(_KEYS[1]), _SECTION.format(_KEYS[0])),
    (_SECTION.format(_KEYS[1]), _SECTION.format("LOT-0099")),
    ("SYNTHETIC TERMS", "MODIFIED TERMS"),                         # non-deadline procurement field
    ("<b:EndDate>", '<b:EndDate customRole="NotADeadline">'),
    ('<b:Note languageID="FRA">', '<b:Note languageID="FRA" customRole="deadline">'),
    ("Matière Z", "Matière B"),                                    # no title-rebinding
    ("Exemple transport anonymisé", "Autre objet"),
    ("Date limite de réception des offres.", "Date limite de réception des offres et prix."),
    ("14h00 locales", "15h00 locales"),
    ("2031-07-22+02:00", "2031-07-20+02:00"),                      # unchanged date forbidden in all-lot
    ("2031-07-01+02:00", "2031-07-13+02:00"),                      # doc change date not tender deadline
    ("<a:TenderingProcess>", "<a:TenderingProcess><a:OpenTenderEvent/>"),
])
def test_cumulative_day_cli_rejects_ambiguous_or_nondeadline_changes_without_writes(tmp_path, capsys, needle, replacement):
    recipe = _manifest(tmp_path, 2)
    prior = tmp_path / "protected.json"
    plain, _ = _publish(capsys, recipe, prior)
    saved = (prior.read_bytes(), prior.stat().st_mtime_ns)
    doc = tmp_path / "day-1.xml"
    before = doc.read_text(encoding="utf-8")
    assert needle in before
    after = before.replace(needle, replacement, 1)
    doc.write_text(after, encoding="utf-8")
    rejected = _view(capsys, recipe)
    assert rejected["status"] == "needs_review" and "confirm_sha256" not in rejected
    target = tmp_path / "must-not-create.json"
    with pytest.raises(SystemExit) as exc:
        _view(capsys, recipe, "--confirm", plain["confirm_sha256"], "--with-baseline", "-o", str(target))
    assert exc.value.code == 1 and not target.exists()
    assert saved == (prior.read_bytes(), prior.stat().st_mtime_ns) and doc.read_text(encoding="utf-8") == after


@pytest.mark.parametrize("op", ["missing", "extra", "duplicate"])
def test_cumulative_day_cli_rejects_actual_missing_extra_or_duplicate_lot(tmp_path, capsys, op):
    recipe = _manifest(tmp_path, 2)
    doc = tmp_path / "day-1.xml"
    x = doc.read_text(encoding="utf-8")
    start = x.index("<a:ProcurementProjectLot>")
    end = x.index("</a:ProcurementProjectLot>") + len("</a:ProcurementProjectLot>")
    lot = x[start:end]
    if op == "missing":
        x = x[:start] + x[end:]
    else:
        x = x[:start] + lot.replace(_KEYS[1], "LOT-0999" if op == "extra" else _KEYS[0]) + x[start:]
    doc.write_text(x, encoding="utf-8")
    preview = _view(capsys, recipe)
    assert preview["status"] == "needs_review" and "confirm_sha256" not in preview


def test_cumulative_day_user_scope_required_and_wrapper_order_not_identity(tmp_path, capsys):
    recipe = _manifest(tmp_path, 2, bound=False)
    unbound = _view(capsys, recipe)
    assert unbound["status"] == "needs_review" and unbound["issues"][0]["format_gate"] == "daily_project_id_missing"
    assert "confirm_sha256" not in unbound
    recipe = _manifest(tmp_path, 2)
    doc = tmp_path / "day-1.xml"
    x = doc.read_text(encoding="utf-8")
    old = "".join(_REF.format(k) for k in (_HISTORY, *_BIB[:3]))
    new = "".join(_REF.format(k) for k in ("31-101", "31-322", _HISTORY, "31-321"))
    assert x.count(old) == 1
    doc.write_text(x.replace(old, new), encoding="utf-8")
    assert _view(capsys, recipe)["affected_lots"] == sorted(_KEYS)




def test_cumulative_day_bound_subset_does_not_hide_conflicts_outside_delivery_scope(tmp_path, capsys):
    recipe = _manifest(tmp_path, 2)
    cfg = json.loads(recipe.read_bytes())
    cfg["lots"] = [_KEYS[0]]
    recipe.write_text(json.dumps(cfg), encoding="utf-8")
    assert _view(capsys, recipe)["affected_lots"] == [_KEYS[0]]
    doc = tmp_path / "day-1.xml"
    content = doc.read_text(encoding="utf-8")
    start = content.index("<a:ProcurementProjectLot>")
    end = content.index("</a:ProcurementProjectLot>") + len("</a:ProcurementProjectLot>")
    assert _KEYS[1] in content[start:end] and _KEYS[0] not in content[start:end]
    for dirty in (content[:start] + content[end:],
                  content[:start] + content[start:end].replace("SYNTHETIC TERMS", "CHANGED") + content[end:]):
        doc.write_text(dirty, encoding="utf-8")
        verdict = _view(capsys, recipe)
        assert verdict["status"] == "needs_review" and "confirm_sha256" not in verdict



def test_cumulative_day_default_parser_keeps_lookup_admission_unchanged():
    with pytest.raises(ValueError, match="ProcurementProject/ID"):
        parse_dila_notice(_day(0).encode(), "time.reception-des-offres", _DAILY + "01/31-101.xml")



def test_cumulative_issuance_chronology_compares_aware_clocks(tmp_path, capsys):
    recipe = _manifest(tmp_path, 2)
    target = tmp_path / "day-1.xml"
    after = target.read_text(encoding="utf-8")
    # Same UTC instant as the prior issue, despite a different literal local clock/offset.
    after = (after.replace("2031-07-01+01:00", "2031-06-30+01:00", 1)
             .replace("13:45:12.123+01:00", "12:45:12.123+01:00", 1)
             .replace("2031-07-01+02:00", "2031-06-30+02:00", 1)
             .replace("du 1 juillet 2031,", "du 30 juin 2031,", 1))
    target.write_text(after, encoding="utf-8")
    result = _view(capsys, recipe)
    assert result["status"] == "needs_review" and "confirm_sha256" not in result
    assert result["issues"][0]["reason"] == "dila_wrapper_history_mismatch"



def test_cumulative_day_cannot_decrease_revision_version_on_same_notice_uuid(tmp_path, capsys):
    recipe = _manifest(tmp_path, 2)
    old, new = (tmp_path / "day-0.xml", tmp_path / "day-1.xml")
    old.write_text(old.read_text(encoding="utf-8").replace("<b:VersionID>01", "<b:VersionID>02"), encoding="utf-8")
    latest = (new.read_text(encoding="utf-8").replace(_IDS[1], _IDS[0])
              .replace(_IDS[0] + "-01</d:ChangedNoticeIdentifier>", _IDS[0] + "-02</d:ChangedNoticeIdentifier>"))
    new.write_text(latest, encoding="utf-8")
    result = _view(capsys, recipe)
    assert result["status"] == "needs_review" and "confirm_sha256" not in result
    assert result["issues"][0]["format_gate"] == "daily_project_id_missing"



@pytest.mark.parametrize(("last_version", "expected"), [
    ("01", "needs_review"), ("03", "needs_review"), ("04", "ready_for_review"),
])
def test_cumulative_versions_are_monotone_even_when_uuid_recurs_after_another_notice(
    tmp_path, capsys, last_version, expected,
):
    recipe = _manifest(tmp_path, 3)
    old, middle, last = (tmp_path / f"day-{i}.xml" for i in (0, 1, 2))
    old.write_text(old.read_text(encoding="utf-8").replace("<b:VersionID>01", "<b:VersionID>03"), encoding="utf-8")
    prev = middle.read_text(encoding="utf-8").replace(_IDS[0] + "-01</d:", _IDS[0] + "-03</d:")
    middle.write_text(prev, encoding="utf-8")
    repeated = (last.read_text(encoding="utf-8").replace(_REVISIONS[2], _IDS[0])
                .replace("<b:VersionID>01", f"<b:VersionID>{last_version}"))
    last.write_text(repeated, encoding="utf-8")
    result = _view(capsys, recipe)
    assert result["status"] == expected
    if expected == "needs_review":
        assert "confirm_sha256" not in result
        assert any(x["reason"] == "dila_notice_version_not_increasing" and x["notice_index"] == 2
                   for x in result["issues"])
    else:
        assert "confirm_sha256" in result and result["affected_lots"] == sorted(_KEYS)
        assert [notice["revision"].rsplit("-", 1)[1] for notice in result["notices"]] == ["03", "01", "04"]


def test_cumulative_first_has_no_unseen_same_uuid_predecessor_at_equal_or_newer_version(tmp_path, capsys):
    job = _manifest(tmp_path, 2)
    first = tmp_path / "day-0.xml"
    data = first.read_text(encoding="utf-8")
    for bad in ("01", "02"):
        corrupt = data.replace("a000bbbb-1111-2222-3333-0123456789ab-01", f"{_IDS[0]}-{bad}")
        assert corrupt != data
        first.write_text(corrupt, encoding="utf-8")
        result = _view(capsys, job)
        assert result["status"] == "needs_review" and "confirm_sha256" not in result
        assert result["issues"][0]["notice_index"] == 0



@pytest.mark.parametrize(("second_version", "expected"), [
    ("01", "needs_review"), ("05", "ready_for_review"),
])
def test_cumulative_unseen_parent_uuid_only_seeds_rejection_floor(tmp_path, capsys, second_version, expected):
    job = _manifest(tmp_path, 2)
    first, second = (tmp_path / f"day-{i}.xml" for i in (0, 1))
    text = first.read_text(encoding="utf-8").replace("a000bbbb-1111-2222-3333-0123456789ab-01", _IDS[1] + "-04")
    first.write_text(text, encoding="utf-8")
    text = second.read_text(encoding="utf-8").replace("<b:VersionID>01", f"<b:VersionID>{second_version}")
    second.write_text(text, encoding="utf-8")
    result = _view(capsys, job)
    assert result["status"] == expected
    if expected == "needs_review":
        assert "confirm_sha256" not in result
        assert result["issues"][0]["reason"] == "dila_notice_version_not_increasing"
    else:
        assert result["baseline_predecessor"] == _IDS[1] + "-04"
        assert result["source_identity_authenticated"] is False
