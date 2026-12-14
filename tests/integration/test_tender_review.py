"""Teaching, scope review and local delivery on synthetic French notice texts."""
from __future__ import annotations

import hashlib
import json

import pytest

from omnicrawler.cli import main
from omnicrawler.services.tender_review import review_tenders

PROC = "01234567-1234-1234-1234-0123456789ab"


def _id(i):
    return f"12345678-1234-1234-1234-0123456789ab-{i:02d}"


def _notice(i, dates):
    lines = [f"Identifiant de la procédure : {PROC}"]
    for k, date in enumerate(dates, 1):
        lines += [f"5.1 Identifiant technique du lot : LOT-{k:04d}",
                  "Date limite de demande d’informations complémentaires : 02/01/2026 à 12:00",
                  f"Date limite de réception des offres : {date}/01/2026 à 14:00 (UTC+02:00)"]
    if i > 1:
        lines.append(f"Version de l’avis antérieur à modifier : {_id(i-1)}")
    lines.append(f"Identifiant/version de l’avis : {_id(i)}")
    return "\n".join(lines)


def _save(path, data):
    path.write_text(json.dumps(data), encoding="utf8")
    return path


def _task(root, *dates):
    sources = []
    for i, values in enumerate(dates, 1):
        path = root / f"{i}.txt"
        path.write_text(_notice(i, values), encoding="utf8")
        sources.append({"file": path.name, "source": f"https://public.example/{i}"})
    return _save(root / f"task-{len(dates)}.json", {"rule": {"selector": "time.reception-des-offres"},
                                                  "notices": sources})


def _publish(path, out, **kwargs):
    report = review_tenders(path, **kwargs)
    return review_tenders(path, confirm=report["confirm_sha256"], with_baseline=True, output=out, **kwargs)


def test_cli_carries_original_evidence_and_handles_one_selected_lot(tmp_path, capsys):
    task = _task(tmp_path, ["11", "11", "11"], ["12", "13", "11"])
    spec = json.loads(task.read_bytes())
    _save(task, {**spec, "lots": ["LOT-0002"]})
    cmd = ["delivery", "tender-review", str(task)]
    main(cmd)
    report = json.loads(capsys.readouterr().out)
    assert report["affected_lots"] == ["LOT-0002"]
    alternative = report["notices"][1]["contrasts"][1]
    assert alternative["lot"] == "LOT-0002" and alternative["locator"] == "line/6"
    assert alternative["selected_locator"] == "line/7"
    assert report["change_counts"] == {"total_on_prefix": 2, "selected": 1}
    dest = tmp_path / "complete.json"
    main([*cmd, "--confirm", report["confirm_sha256"], "--with-baseline", "--output", str(dest)])
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["sha256"] == hashlib.sha256(dest.read_bytes()).hexdigest()
    fields = [row["fields"]["wall_deadline"] for row in json.loads(dest.read_bytes())["records"]]
    assert [f["revision"] for f in fields] == [_id(1), _id(2), _id(1)]
    assert fields[1]["value"] == "2026-01-13T14:00:00"
    assert fields[1]["locator"] == "line/7"
    assert fields[1]["sha256"] == hashlib.sha256((tmp_path / "2.txt").read_bytes()).hexdigest()


def test_recheck_input_and_no_overwrite(tmp_path):
    task = _task(tmp_path, ["11"], ["12"])
    digest = review_tenders(task)["confirm_sha256"]
    dest = tmp_path / "delivery.json"
    (tmp_path / "2.txt").write_text(_notice(2, ["13"]), encoding="utf8")
    with pytest.raises(ValueError):
        review_tenders(task, confirm=digest, with_baseline=True, output=dest)
    assert not dest.exists()
    _publish(task, dest)
    with pytest.raises(FileExistsError):
        _publish(task, dest)


@pytest.mark.parametrize(("old", "new", "reason"), [
    (PROC, PROC[:-1] + "c", "predecessor_mismatch"),
    (_id(1), _id(9), "predecessor_mismatch"),
    (_id(2), _id(1), "duplicate_revision"),
    ("UTC+02:00", "UTC+02:30", "inconsistent_offsets"),
    ("UTC+02:00", "UTC+15:00", "material_unavailable"),
    ("LOT-0001", "LOT-0002", "incomplete_coverage"),
    ("LOT-0001", "unknown", "material_unavailable"),
    ("Date limite de réception des offres", "Ouverture", "material_unavailable"),
    ("14:00", "25:00", "material_unavailable"),
    ("LOT-0001", "LOT-0001\nLot: LOT-0001", "material_unavailable"),
])
def test_missing_or_ambiguous_evidence_blocks_delivery(tmp_path, old, new, reason):
    task = _task(tmp_path, ["11"], ["12"])
    (tmp_path / "2.txt").write_text(_notice(2, ["12"]).replace(old, new), encoding="utf8")
    report = review_tenders(task)
    assert report["status"] == "needs_review" and "confirm_sha256" not in report
    assert reason in {i["reason"] for i in report["issues"]}


@pytest.mark.parametrize("claim", [
    "Au lieu de date de réception des offres au 11/01/26 lire date de réception des offres au 12/01/26",
    "La date limite de remise des offres est repoussée pour l'ensemble des lots.",
])
def test_correction_text_disagrees_with_unchanged_table(tmp_path, claim):
    task = _task(tmp_path, ["11"], ["11"])
    with (tmp_path / "2.txt").open("a", encoding="utf8") as stream:
        stream.write(f"\nDescription des changements: {claim}")
    r = review_tenders(task)
    assert r["issues"][0]["reason"] == "deadline_claim_conflicts_with_table"
    assert r["issues"][0]["locator"] == "line/7"
    assert "confirm_sha256" not in r


def test_reuse_compared_ai_rule_without_network_and_reject_mutation(tmp_path, monkeypatch):
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("network access"))
    task = _task(tmp_path, ["11"], ["12"])
    selector = "time.reception-des-offres"
    cid = hashlib.sha256(f"deadline:css:time:{selector}".encode()).hexdigest()[:20]
    candidate = {"origin": "llm", "field": "deadline", "rule_type": "css",
                 "old_rule": "time", "new_rule": selector, "candidate_id": cid}
    preview = {"status": "preview", "candidates": [{"candidate": candidate, "comparison": {"improves_safely": True}}]}
    _save(tmp_path / "preview.json", preview)
    _save(task, {**json.loads(task.read_bytes()), "rule": {"preview": "preview.json", "candidate_id": cid}})
    assert review_tenders(task)["rule"]["selector"] == selector
    candidate["new_rule"] = "time"
    _save(tmp_path / "preview.json", preview)
    with pytest.raises(ValueError):
        review_tenders(task)


@pytest.mark.parametrize("selector", ["time", ".demande-dinformations-complementaires", "time:first", "*"])
def test_no_generic_or_clarification_selector(tmp_path, selector):
    task = _task(tmp_path, ["11"], ["12"])
    _save(task, {**json.loads(task.read_bytes()), "rule": {"selector": selector}})
    assert review_tenders(task)["status"] == "needs_review"


def test_repeat_and_continuation_skip_unchanged_middle_revision(tmp_path):
    first = _task(tmp_path, ["11", "11"], ["11", "12"])
    receipt = _publish(first, tmp_path / "first.json")
    prior = dict(previous_input=first, previous_sha256=receipt["sha256"])
    assert review_tenders(first, **prior)["status"] == "no_selected_changes"
    middle = _task(tmp_path, ["11", "11"], ["11", "12"], ["11", "12"])
    report = review_tenders(middle, **prior)
    assert report["status"] == "no_selected_changes" and report["affected_lots"] == []
    assert "confirm_sha256" not in report
    final = _task(tmp_path, ["11", "11"], ["11", "12"], ["11", "12"], ["15", "12"])
    report = review_tenders(final, **prior)
    assert report["affected_lots"] == ["LOT-0001"]
    assert report["continuation"]["new_revisions"] == 2
    assert len(report["pending_changes"]) == 1
    checked = _publish(final, tmp_path / "final.json", **prior)
    assert checked["sha256"] == _publish(final, tmp_path / "full.json")["sha256"]


def test_missing_file_recover_and_path_restriction(tmp_path):
    task = _task(tmp_path, ["11"], ["12"])
    saved = tmp_path / "held.txt"
    (tmp_path / "2.txt").rename(saved)
    assert review_tenders(task)["status"] == "needs_review"
    saved.rename(tmp_path / "2.txt")
    assert review_tenders(task)["status"] == "ready_for_review"
    data = json.loads(task.read_bytes())
    data["notices"][1]["file"] = "../other.txt"
    assert review_tenders(_save(task, data))["status"] == "needs_review"


def test_html_archives_ignore_non_content_and_keep_original_bytes(tmp_path):
    task = _task(tmp_path, ["11"], ["12"])
    spec = json.loads(task.read_bytes())
    for i, item in enumerate(spec["notices"]):
        rows = (tmp_path / item["file"]).read_text(encoding="utf8").splitlines()
        item["file"] = f"{i}.html"
        body = "".join(f"<p><strong>{label}</strong>: {value}</p>"
                       for label, value in (row.split(" : ", 1) for row in rows))
        (tmp_path / item["file"]).write_text(
            "<html><body><script>Lot : LOT-0002</script><div hidden>Lot : LOT-0010</div>"
            + body + "</body></html>", encoding="utf8")
    report = review_tenders(_save(task, spec))
    change, = report["changes"]
    assert change["after"]["locator"] == "block/4"
    assert change["after"]["sha256"] == hashlib.sha256((tmp_path / "1.html").read_bytes()).hexdigest()


def test_failed_approval_cannot_advance_after_rule_edit(tmp_path):
    task = _task(tmp_path, ["11"], ["12"])
    digest = review_tenders(task)["confirm_sha256"]
    data = json.loads(task.read_bytes())
    data["rule"]["selector"] = ".reception-des-offres"
    _save(task, data)
    assert review_tenders(task)["confirm_sha256"] != digest
    with pytest.raises(ValueError):
        review_tenders(task, confirm=digest, output=tmp_path / "invalid.json", with_baseline=True)
    assert not (tmp_path / "invalid.json").exists()


_ONLY_2 = [
    "2.1.4 Informations générales",
    "Informations complémentaires : Report de la date limite de remise des offres pour le lot",
    "n°2 uniquement.",
]


def _scope_task(root, new, *, early=(), sections=(), titles=(1, 2, 3), fmt="txt"):
    path = _task(root, ["11"] * 3, new)
    lines = _notice(2, new).splitlines()
    for n, title in reversed(list(enumerate(titles, 1))):
        if title:
            index = lines.index(f"5.1 Identifiant technique du lot : LOT-{n:04d}")
            lines.insert(index + 1, f"Titre : Lot n°{title} : Article témoin")
    lines[1:1] = early
    lines[-1:-1] = sections
    if fmt == "html":
        _save(path, {**json.loads(path.read_bytes()), "notices": [
            {"file": "1.txt", "source": "https://public.example/1"},
            {"file": "2.html", "source": "https://public.example/2"},
        ]})
        (root / "2.html").write_text("".join(f"<p>{line}</p>" for line in lines), encoding="utf8")
    else:
        if fmt == "indexed":
            lines = [f"L{i}@P2: {line}" for i, line in enumerate(lines, 101)]
        (root / "2.txt").write_text("\n".join(lines), encoding="utf8")
    return path


def _scope_section(*lots):
    return [
        "10.1 Modification",
        *(f"Identifiant de la section : LOT-{n:04d}" for n in lots),
        "Description des modifications : Report de la date limite de réception des",
        "offres.",
    ]


@pytest.mark.parametrize(("new", "titles", "sections"), [
    (["12", "11", "11"], (1, 2, 3), ()),  # wrong lot
    (["12", "12", "11"], (1, 2, 3), ()),  # extra lot
    (["11"] * 3, (1, 2, 3), ()),  # no change
    (["11", "12", "11"], (1, None, 3), ()),  # never infer the business ID by position
    (["11", "12", "11"], (2, 2, 3), ()),  # ambiguous title
    (["11", "12", "11"], (1, 2, 3), _scope_section(1)),  # incompatible declarations
])
def test_early_scope_holds_snapshot_and_rejects_stale_cli_confirmation(tmp_path, capsys, new, titles, sections):
    path = _scope_task(tmp_path, ["11", "12", "11"], early=_ONLY_2)
    digest = review_tenders(path)["confirm_sha256"]
    old = tmp_path / "accepted.json"
    _publish(path, old)
    old_bytes = old.read_bytes()
    _scope_task(tmp_path, new, early=_ONLY_2, titles=titles, sections=sections)
    main(["delivery", "tender-review", str(path)])
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "needs_review" and "confirm_sha256" not in report
    assert report["issues"][0]["reason"] in {"deadline_claim_conflicts_with_table", "deadline_scope_unresolved"}
    with pytest.raises(ValueError):
        review_tenders(path, confirm=digest, output=tmp_path / "unsafe.json", with_baseline=True)
    assert not (tmp_path / "unsafe.json").exists() and old.read_bytes() == old_bytes


@pytest.mark.parametrize(("fmt", "locator"), [("txt", "line/3"), ("indexed", "L103@P2"), ("html", "block/3")])
def test_early_scope_resolves_explicit_title_and_keeps_locator(tmp_path, fmt, locator):
    task = _scope_task(tmp_path, ["12", "11", "11"], early=_ONLY_2, titles=(2, 1, 3), fmt=fmt)
    report = review_tenders(task)
    assert report["status"] == "ready_for_review" and report["affected_lots"] == ["LOT-0001"]
    claim, = report["notices"][1]["claims"]
    assert claim["declared_lots"] == ["LOT-0001"] and claim["locator"] == locator
    assert claim["scope_locators"] and claim["scope_locators"][-1] != locator


@pytest.mark.parametrize(("section", "new"), [
    ((1, 2), ["12", "11", "11"]),
    ((1, 2), ["12", "12", "12"]),
    ((1, 99), ["12", "11", "11"]),
    ((1, 1), ["12", "11", "11"]),
])
def test_scope_checked_before_requested_subset(tmp_path, section, new):
    path = _scope_task(tmp_path, new, sections=_scope_section(*section))
    data = json.loads(path.read_bytes())
    report = review_tenders(_save(path, {**data, "lots": ["LOT-0001"]}))
    assert report["status"] == "needs_review" and "confirm_sha256" not in report
    assert report["issues"][0]["reason"] in {"deadline_claim_conflicts_with_table", "deadline_scope_unresolved"}


def test_valid_structural_scope_allows_selected_subset(tmp_path):
    path = _scope_task(tmp_path, ["12", "12", "11"], sections=_scope_section(1, 2))
    data = json.loads(path.read_bytes())
    report = review_tenders(_save(path, {**data, "lots": ["LOT-0001"]}))
    assert report["status"] == "ready_for_review" and report["affected_lots"] == ["LOT-0001"]
    claim, = report["notices"][1]["claims"]
    assert claim["declared_lots"] == ["LOT-0001", "LOT-0002"] and len(claim["scope_locators"]) >= 2
    _publish(path, tmp_path / "safe.json")


def test_unrelated_scope_is_not_authority(tmp_path):
    task = _scope_task(tmp_path, ["11", "12", "11"], early=[
        "Informations complémentaires : Report de la date limite de demande de renseignements pour le lot n°1 uniquement.",
        "Titre : Report de la date limite de réception des offres pour le lot n°3 uniquement.",
    ], sections=[
        "10.1 Changement", "Identifiant de la section : LOT-0001",
        "Description des changements : Pour le lot 1, une variante uniquement sur la nature du matériau.",
        "10.2 Changement", "Description des changements : Report de la date limite de réception des offres.",
    ])
    report = review_tenders(task)
    assert report["status"] == "ready_for_review" and report["affected_lots"] == ["LOT-0002"]


@pytest.mark.parametrize(("new", "ready"), [
    (["11", "11", "11"], False),
    (["12", "11", "11"], False),
    (["12", "12", "12"], False),
    (["12", "12", "11"], True),
])
@pytest.mark.parametrize("wrapped", [False, True])
def test_quoted_deadline_followed_by_replacement_is_one_change(tmp_path, capsys, new, ready, wrapped):
    # Synthetic values; eForms can place the field name and the replacement in adjacent sentences.
    lines = _scope_section(1, 2)[:3] + [
        'Description des modifications : Article "5.1.12"',
        'Objet "Date limite de réception des offres".',
        'Au lieu de : "11/01/2026 à 14:00" LIRE : "12',
        '/01/2026 à 14:00"',
    ]
    if not wrapped:
        lines[4:6] = [" ".join(lines[4:6])]
    path = _scope_task(tmp_path, new, sections=lines, fmt="indexed")
    main(["delivery", "tender-review", str(path)])
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == ("ready_for_review" if ready else "needs_review")
    assert ("confirm_sha256" in report) == ready
    claim, = report["notices"][1]["claims"]
    assert claim["declared_lots"] == ["LOT-0001", "LOT-0002"]
    assert claim["locator"].endswith("@P2") and len(claim["scope_locators"]) == len(lines) - 1


@pytest.mark.parametrize("boundary", [
    "10.2 Modification",
    "Description des changements : Ouverture des plis",
    "Titre : Nouvelle rubrique",
    "Avis sur les conditions de livraison.",
])
def test_quoted_deadline_never_borrows_a_different_change(tmp_path, boundary):
    lines = _scope_section(2)[:2] + [
        'Description des modifications : Objet "Date limite de réception des offres".',
        boundary,
        'Au lieu de : "11/01/2026 à 14:00" LIRE : "12/01/2026 à 14:00"',
    ]
    report = review_tenders(_scope_task(tmp_path, ["11"] * 3, sections=lines))
    assert report["status"] == "no_selected_changes" and not report["notices"][1]["claims"]


@pytest.mark.parametrize(("first", "new", "status"), [
    ("Report de la date limite de réception des offres.", ["12", "12", "11"], "ready_for_review"),
    ("Report de la date limite de réception des offres.", ["12", "11", "11"], "needs_review"),
    ("Variante sur la nature du matériau.", ["11", "12", "11"], "ready_for_review"),
    ("Variante sur la nature du matériau.", ["12", "12", "11"], "needs_review"),
])
def test_independent_deadline_sections_cover_only_their_own_lots(tmp_path, first, new, status):
    lines = [*_scope_section(1)[:2], "Description des modifications : " + first, *_scope_section(2)]
    report = review_tenders(_scope_task(tmp_path, new, sections=lines))
    assert report["status"] == status
    assert ("confirm_sha256" in report) == (status == "ready_for_review")


@pytest.mark.parametrize("ending", [
    ["sur le point 2.4", "pour le lot n°2 uniquement."],
    [*("texte de continuation" for _ in range(8)), "pour le lot n°2 uniquement."],
    ["pour le lot n°2 ou n°3."],
    ["pour le lot n°9 uniquement."],
])
def test_wrapped_or_uncertain_scope_cannot_authorize_the_wrong_lot(tmp_path, ending):
    early = ["Informations complémentaires : Report de la date limite de remise des offres", *ending]
    report = review_tenders(_scope_task(tmp_path, ["12", "11", "11"], early=early))
    assert report["status"] == "needs_review" and "confirm_sha256" not in report


def test_negated_change_never_authorizes_a_matching_change(tmp_path):
    early = ["Informations complémentaires : Aucun report de la date limite de remise des offres pour le lot n°2 uniquement."]
    report = review_tenders(_scope_task(tmp_path, ["11", "12", "11"], early=early))
    assert report["status"] == "needs_review" and "confirm_sha256" not in report


def test_section_scope_survives_document_flag_without_crossing_sections(tmp_path):
    sections = _scope_section(2)
    sections.insert(2, "Documents modifiés : oui")
    task = _scope_task(tmp_path, ["12", "11", "11"], sections=sections)
    assert review_tenders(task)["status"] == "needs_review"
    task = _scope_task(tmp_path, ["11", "12", "11"], sections=sections)
    assert review_tenders(task)["status"] == "ready_for_review"
