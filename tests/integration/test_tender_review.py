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
