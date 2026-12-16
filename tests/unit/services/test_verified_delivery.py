"""A read-only receipt preview never opens a pending or mixed delivery."""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from omnicrawler.sdk import DatasetReader
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.verified_delivery import VerifiedDeliveryUnavailableError, read_verified_delivery


def _run(tmp_path: Path, rows: list[dict]):
    root = tmp_path / "task.json"
    root.write_text(json.dumps({
        "project": {"name":"receipt-preview", "root":".","workspace":"work"},
        "source": {"kind":"file", "local_files":["input.json"]},
        "extract": {"mode":"json", "item_path":"$[*]"},
        "plugins": {"paths":[], "enabled_market_plugins":[]},
        "ai": {"mode":"disabled"}, "updates":{"enabled":False},
        "egress": {"enabled":False},
        "outputs": {"jsonl":True,"csv":True,"xlsx":False,"verify_records_csv":True,"verify_jsonl":True},
    }), encoding="utf-8")
    (tmp_path / "input.json").write_text(json.dumps(rows), encoding="utf-8")
    report = ApplicationService(root).run()
    assert report["status"] == "succeeded"
    return root, tmp_path / "work", report["run_id"]


def test_receipt_preview_uses_real_product_and_preserves_formats(tmp_path, capsys):
    from omnicrawler.cli import main

    rows = [{"amount":"0017","ready":False,"null":None}, {"amount":"1E3","ready":True,"null":None}]
    _, work, run = _run(tmp_path, rows)
    sdk = DatasetReader(work)
    result = sdk.verified_preview(run, limit=1)
    assert result.placement == "published"
    assert result.records_total == 2 and len(result.records) == 1 and result.files_verified > 3
    assert result.records[0]["data"] == rows[0]
    csv_result = sdk.verified_preview(run, fmt="csv")
    assert [r["amount"] for r in csv_result.records] == ["0017","1E3"]
    assert [r["ready"] for r in csv_result.records] == ["False","True"]
    capsys.readouterr()
    main(["delivery","read-verified","--workspace",str(work),"--run-id",run,"--limit","1"])
    assert json.loads(capsys.readouterr().out) == json.loads(json.dumps(asdict(result)))


def test_zero_verified_dataset_is_distinct_from_unavailable(tmp_path):
    _, work, run = _run(tmp_path, [])
    preview = read_verified_delivery(work, run)
    assert preview.records == () and preview.records_total == 0
    with pytest.raises(VerifiedDeliveryUnavailableError, match="没有已结束"):
        read_verified_delivery(work, "no-such-run")


def test_rollback_reads_only_complete_same_receipt_and_one_tree(tmp_path):
    _, work, run = _run(tmp_path, [{"amount":"29"}])
    out = work / "output"
    # Controlled own fixture: simulate two rolling paths becoming the next
    # generation. One distinct stash alone cannot custody both old products.
    def stage(stamp):
        root = out / stamp / ".rollback"
        root.mkdir(parents=True)
        return root
    first, second = stage(".delivery-owned-a"), stage(".delivery-owned-b")
    rolling_csv, rolling_jsonl = out / "records.csv", out / "records.jsonl"
    old_jsonl = rolling_jsonl.read_bytes()
    old_csv = rolling_csv.read_bytes()
    (first / rolling_csv.name).write_bytes(old_csv)
    (second / rolling_jsonl.name).write_bytes(old_jsonl)
    rolling_jsonl.write_bytes(old_jsonl.replace(b'"29"',b'"31"'))
    rolling_csv.write_bytes(old_csv.replace(b',29',b',31'))
    assert rolling_jsonl.read_bytes() != old_jsonl and rolling_csv.read_bytes() != old_csv
    with pytest.raises(VerifiedDeliveryUnavailableError, match="已确认回执不一致"):
        read_verified_delivery(work, run)
    (first / rolling_jsonl.name).write_bytes(old_jsonl)
    selected = read_verified_delivery(work, run)
    assert selected.placement == "prior_receipt_in_rollback"
    assert selected.records[0]["data"]["amount"] == "29"
    assert next(DatasetReader(work).records())["data"]["amount"] == "31"
    # Even a readable captured records file is insufficient when a side-file
    # owned by the same receipt is no longer available.
    (out / "artifact_integrity.json").unlink()
    with pytest.raises(VerifiedDeliveryUnavailableError, match="已确认回执不一致"):
        read_verified_delivery(work, run)


def test_manual_rollover_is_not_a_confirmed_snapshot(tmp_path):
    task, work, run = _run(tmp_path, [{"amount":"29"}])
    assert read_verified_delivery(work, run).records_total == 1
    ApplicationService(task).export(run)
    with pytest.raises(VerifiedDeliveryUnavailableError, match="已确认回执不一致"):
        read_verified_delivery(work, run)
