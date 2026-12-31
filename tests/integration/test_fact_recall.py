"""Cross-project fact recall from explicit citations and verified source observations."""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.services import catalog_facts as facts
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.fact_recall import recall_fact_usage

KEYS = ["namespace", "sku", "variant", "region", "currency", "tax", "unit"]


def task(root: Path, name: str, rows: list[dict], *, run: bool = True) -> Path:
    root.mkdir(parents=True)
    (root / "catalog.json").write_text(json.dumps(rows), encoding="utf-8")
    path = root / "task.json"
    path.write_text(json.dumps({
        "project": {"name": name, "workspace": "work", "task_id": name, "root": "."},
        "source": {"kind": "file", "local_files": ["catalog.json"]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {k: {"path": k} for k in rows[0]}},
        "updates": {"identity_fields": KEYS},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    if run:
        result = ApplicationService(path).run()
        assert result["status"] == "succeeded", result
    return path


def ident(sku: str) -> dict:
    return dict(zip(KEYS, ["tools", sku, "green", "CN", "CNY", "included", "box"], strict=True))


def rows_with_prices(prices: dict[str, int]) -> list[dict]:
    return [{**ident(sku), "maker": "Arc", "model": "E3", "price": str(price)} for sku, price in prices.items()]


def share(source: Path, target: Path, fields: list[str]) -> str:
    preview = facts.grant(source, target, fields)
    gid = facts.grant(source, target, fields, confirm=preview["confirm_sha256"])["grant_id"]
    result = facts.use(source, target, gid)
    assert result["status"] == "referenced" and result["record_count"] == 2
    return gid


def db_sha(path: Path) -> bytes:
    return hashlib.sha256((path.parent / "work" / "state.sqlite3").read_bytes()).digest()


def test_recall_hits_only_citing_records_for_the_changed_field(tmp_path: Path, capsys, monkeypatch) -> None:
    source = task(tmp_path / "source", "catalog", rows_with_prices({"sku-1": 100, "sku-2": 101}))
    consumers = [task(tmp_path / name, name, [ident("sku-1"), ident("sku-2")]) for name in ("first", "second")]
    bystander = task(tmp_path / "tame-name", "third", [ident("sku-1"), ident("sku-2")])
    for consumer in consumers:
        share(source, consumer, ["maker=7200", "model=3600", "price=3600"])
    rows = rows_with_prices({"sku-1": 100, "sku-2": 101})
    rows[0]["price"] = "120"
    (source.parent / "catalog.json").write_text(json.dumps(rows), encoding="utf-8")
    assert ApplicationService(source).run()["status"] == "succeeded"
    before = [db_sha(path) for path in [source, *consumers, bystander]]
    report = recall_fact_usage(source, "price", [*consumers, bystander])
    assert [db_sha(path) for path in [source, *consumers, bystander]] == before
    hits = report["hits"]
    assert len(hits) == 2 and {hit["project"] for hit in hits} == {"first", "second"}
    assert all(hit["verification"] == "verified" and hit["field"] == "price" for hit in hits)
    assert all(hit["change"] == "changed" for hit in hits)
    assert all("120" not in json.dumps(hit) and "Arc" not in json.dumps(report) for hit in hits)
    assert report["summary"]["verified_records"] == 2 and report["summary"]["insufficient_records"] == 0
    assert report["summary"]["projects_with_hits"] == 2 and report["summary"]["hit_files"] == 4
    assert all(entry["present"] for entry in report["files"])
    assert "third" not in {hit["project"] for hit in hits}
    assert report["projects_scanned"] == 3 and report["skipped_projects"] == 0
    # The unchanged SKU and unchanged fields must not be recalled.
    assert recall_fact_usage(source, "maker", [consumers[0], consumers[1]])["hits"] == []
    assert recall_fact_usage(source, "price", [consumers[0], consumers[1]])["summary"]["verified_records"] == 2
    # Rebuilding from the same files is deterministic, and a new report is write-once.
    assert recall_fact_usage(source, "price", [*consumers, bystander]) == report
    output = tmp_path / "recall.json"
    cli = tmp_path / "cli.json"
    assert recall_fact_usage(source, "price", [*consumers, bystander], output=output) == report
    assert json.loads(output.read_text(encoding="utf-8")) == report
    with pytest.raises(FileExistsError):
        recall_fact_usage(source, "price", [*consumers, bystander], output=output)
    main(["delivery", "fact-recall", "-c", str(source), "--field", "price", "--project", str(consumers[0]),
          "--project", str(consumers[1]), "--project", str(bystander), "--output", str(cli)])
    printed = json.loads(capsys.readouterr().out)
    assert printed == report
    # Reject a field that the source does not deliver and duplicate or non-catalog consumers.
    with pytest.raises(ValueError):
        recall_fact_usage(source, "unknown", [consumers[0]])
    with pytest.raises(ValueError):
        recall_fact_usage(source, "price", [consumers[0], consumers[0]])
    (consumers[0].parent / "work" / "not-a-receipt.json").write_text("{}", encoding="utf-8")
    assert recall_fact_usage(source, "price", [*consumers, bystander]) == report


def test_recall_separates_insufficient_evidence_from_verified_hits(tmp_path: Path, monkeypatch) -> None:
    source = task(tmp_path / "source", "catalog", rows_with_prices({"sku-1": 100, "sku-2": 101}))
    names = ["edited", "moved", "revoked", "expired", "fresh"]
    consumers = {name: task(tmp_path / name, name, [ident("sku-1"), ident("sku-2")]) for name in names}
    grants = {name: share(source, consumer, ["maker=7200", "model=3600", "price=3600"])
              for name, consumer in consumers.items()}
    rows = rows_with_prices({"sku-1": 100, "sku-2": 101})
    rows[0]["price"] = "130"
    (source.parent / "catalog.json").write_text(json.dumps(rows), encoding="utf-8")
    assert ApplicationService(source).run()["status"] == "succeeded"
    baseline = recall_fact_usage(source, "price", list(consumers.values()))
    assert len(baseline["hits"]) == 5 and baseline["summary"]["verified_records"] == 5
    # A manual edit changes the target delivery line; the old receipt still identifies the record.
    path = consumers["edited"].parent / "work" / "output" / "records.jsonl"
    path.write_bytes(path.read_bytes().replace(b"sku-1", b"sku-9", 1))
    # A moved old file is missing, not silently treated as unaffected.
    shutil.move(str(consumers["moved"].parent / "work" / "output" / "records.jsonl"),
                str(consumers["moved"].parent / "work" / "output" / "old-records.jsonl"))
    facts.revoke(source, grants["revoked"])
    # A malformed receipt in a selected project is surfaced as an evidence gap.
    (consumers["fresh"].parent / "work" / "fact-reference-corrupt.json").write_text("{", encoding="utf-8")
    report = recall_fact_usage(source, "price", list(consumers.values()))
    by_project = {}
    for hit in report["hits"]:
        by_project.setdefault(hit["project"], []).append(hit)
    assert len(by_project["edited"]) == 1 and all(hit["verification"] == "insufficient" for hit in by_project["edited"])
    assert all("target_line_missing_or_edited" in hit["reasons"] for hit in by_project["edited"])
    assert all(hit["record_id"] for hit in by_project["edited"])
    assert all("target_file_missing" in hit["reasons"] for hit in by_project["moved"])
    assert all("source_revoked" in hit["reasons"] for hit in by_project["revoked"])
    assert all("source_revoked" not in hit["reasons"] for hit in by_project["fresh"])
    assert all(hit["verification"] == "verified" for hit in by_project["fresh"])
    assert report["summary"]["invalid_receipts"] == 1 and report["invalid_receipts"][0]["project"] == "fresh"
    from datetime import timedelta

    later = facts._now() + timedelta(hours=2)
    monkeypatch.setattr(facts, "_now", lambda: later)
    expired = recall_fact_usage(source, "price", [consumers["expired"], consumers["fresh"]])
    expired_by_project = {}
    for hit in expired["hits"]:
        expired_by_project.setdefault(hit["project"], []).append(hit)
    assert expired_by_project.keys() == {"expired", "fresh"}
    assert all("field_expired" in hit["reasons"] for hit in expired["hits"])
    # Corrupting the source delivery means the changed values cannot be verified; every cited scope is still listed.
    facts_path = source.parent / "work" / "output" / "records.jsonl"
    facts_path.write_bytes(facts_path.read_bytes() + b" ")
    monkeypatch.undo()
    invalid_source = recall_fact_usage(source, "price", [consumers["fresh"]])
    assert len(invalid_source["hits"]) == 2
    assert all("source_unverified" in hit["reasons"] for hit in invalid_source["hits"])
    assert invalid_source["changed"]["source_verified"] is False

