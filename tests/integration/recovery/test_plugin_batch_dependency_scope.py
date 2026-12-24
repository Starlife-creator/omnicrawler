"""Dependency-scoped replay of detailed projection groups (plugin record batches)."""
from __future__ import annotations

import hashlib
import json

from omnicrawler.plugins import signing
from omnicrawler.plugins.plugin_subprocess_adapter import _SubprocessSessionHost
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

PLUGIN = "fixture-dependency-summary"
DATASET = "summary"


def _plugin_source(v2: bool) -> str:
    meta = {
        "name": PLUGIN, "version": "1.0.0", "api_version": 1,
        "plugin_types": ["processor"], "execution_mode": "subprocess",
        "permissions": [], "record_batch_v1": [DATASET],
    }
    return (
        "PLUGIN_METADATA = " + repr(meta) + "\n" +
        "V2 = " + repr(v2) + "\n" +
        "def handle(operation, payload):\n" +
        "    return {}\n"
    )


def _write_plugin(folder, private, *, v2: bool = False) -> str:
    plugin = folder / "plugins_installed" / PLUGIN / "plugin.py"
    plugin.parent.mkdir(parents=True, exist_ok=True)
    plugin.write_text(_plugin_source(v2), encoding="utf-8")
    signing.sign_file(plugin, private)
    return hashlib.sha256(plugin.read_bytes()).hexdigest()


def _write_task(folder, trust, digest: str, *, dedup: bool = False, fields: bool = False):
    for name, value in (("alpha.txt", "alpha"), ("beta.txt", "beta")):
        (folder / name).write_text(value, encoding="utf-8")
    extract = {"mode": PLUGIN, "enrich": False,
               "plugin_batch": {"version": 1, "producer": PLUGIN, "dataset": DATASET}}
    if fields:
        extract["fields"] = {"plugin_record_key": "$.plugin_record_key"}
    if dedup:
        extract["deduplicate_by"] = ["plugin_record_key"]
    task = folder / "task.json"
    task.write_text(json.dumps({
        "config_version": 2,
        "project": {"name": "dependency-batch", "workspace": "work", "root": "."},
        "source": {"kind": "file", "local_files": ["alpha.txt", "beta.txt"]},
        "extract": extract,
        "incremental": {"skip_unchanged": False},
        "crawl": {"max_depth": 0, "max_pages": 6, "concurrency": 1},
        "egress": {"enabled": False},
        "plugins": {
            "runtime_backend": "force_subprocess", "signature_policy": "strict",
            "paths": ["plugins_installed"], "enabled_market_plugins": [PLUGIN],
            "trust_public_key": str(trust),
            "permission_grants": {PLUGIN: {"version": "1.0.0", "artifact_sha256": digest, "permissions": []}},
        },
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }), encoding="utf-8")
    return task


def _wire(monkeypatch, state):
    def call(host, op, payload):
        if op != "processor.process" or "record_batch_offer" not in payload:
            return {"records": []}
        body = payload["result"]["body_b64"]
        if body == "YWxwaGE=":
            group, members = "alpha", [("a1", 10), ("a2", 20)]
            if state["v2"]:
                members.append(("a3", 5))
        elif body == "YmV0YQ==":
            group, members = "beta", [("b1", 3), ("b2", 4)]
        else:
            members = []
            group = "none"
        rows = [{"key": "m:" + group + ":" + name,
                 "data": {"group": group, "member": name, "amount": amount}} for name, amount in members]
        rows.append({"key": "sum:" + group,
                     "data": {"group": group, "member": "SUMMARY",
                              "amount": sum(amount for _, amount in members)}})
        return {"record_batch": {"version": 1, "dataset": DATASET, "rows": rows}}
    monkeypatch.setattr(_SubprocessSessionHost, "call", call)


def _values(folder):
    rows = [json.loads(line)["data"] for line in
            (folder / "work" / "output" / "records.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    return sorted((r.get("group"), r.get("member"), r.get("amount")) for r in rows)


def _alpha_source(report, folder, run_id: str) -> str:
    with StateStore(folder / "work" / "state.sqlite3") as state:
        records = {r["record_id"]: r for r in state.rows(
            "SELECT record_id,data_json FROM records WHERE run_id=?", (run_id,))}
    alpha_ids = {rid for rid, row in records.items() if json.loads(row["data_json"]).get("group") == "alpha"}
    return next(e["from"] for e in report["dependency_graph"]["edges"]
                if e["kind"] == "record_from_source" and e["to"].rsplit(":", 1)[-1] in alpha_ids)


def test_scoped_plugin_batch_member_insertion_protects_unchanged_group(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    wire = {"v2": False}
    _wire(monkeypatch, wire)
    private, public = signing.generate_keypair()
    trust = tmp_path / "fixture.pub.pem"
    trust.write_bytes(public)
    inc = tmp_path / "inc"
    inc.mkdir()
    digest = _write_plugin(inc, private)
    task = _write_task(inc, trust, digest)
    svc = ApplicationService(task)
    first = svc.run()
    assert first["status"] == "succeeded" and first["records"] == 6
    run_id = first["run_id"]
    report = svc.record_dependencies(run_id)
    assert report["status"] == "complete" and report["requires_full_recompute"] is False
    assert {"source", "rule", "field", "record", "projection", "delivery"} <= {
        n["kind"] for n in report["dependency_graph"]["nodes"]}
    source = _alpha_source(report, inc, run_id)
    impact = svc.dependency_impact(run_id, [source])
    assert len(impact["impacted_records"]) == 3
    with StateStore(inc / "work" / "state.sqlite3") as state:
        beta_before = state.rows(
            "SELECT rowid,record_id,data_json,created_at FROM records WHERE run_id=? AND "
            "json_extract(data_json,'$.group')='beta' ORDER BY rowid", (run_id,))
        beta_receipts_before = state.rows(
            "SELECT idempotency_key,payload_json,status FROM stage_checkpoints WHERE run_id=? "
            "AND stage='projected_records' AND json_extract(payload_json,'$.request_fingerprint') "
            "NOT IN (SELECT request_fingerprint FROM records WHERE run_id=? AND "
            "json_extract(data_json,'$.group')='alpha') ORDER BY idempotency_key", (run_id, run_id))
    wire["v2"] = True
    digest2 = _write_plugin(inc, private, v2=True)
    task = _write_task(inc, trust, digest2)
    service = ApplicationService(task)
    result = service.recompute_after_dependency_change(run_id, [source], authorization_scope="task")
    assert result["recompute_mode"] == "scoped_reprocess" and result["status"] == "succeeded"
    assert result["run_id"] == run_id and result["scoped"]["fingerprints"] == 1
    assert len(result["scoped"]["records"]) == 3 and result["scoped"]["reset"]["records"] == 3
    assert result["result"]["reprocessed_responses"] == 1
    with StateStore(inc / "work" / "state.sqlite3") as state:
        beta_after = state.rows(
            "SELECT rowid,record_id,data_json,created_at FROM records WHERE run_id=? AND "
            "json_extract(data_json,'$.group')='beta' ORDER BY rowid", (run_id,))
        beta_receipts_after = state.rows(
            "SELECT idempotency_key,payload_json,status FROM stage_checkpoints WHERE run_id=? "
            "AND stage='projected_records' AND json_extract(payload_json,'$.request_fingerprint') "
            "NOT IN (SELECT request_fingerprint FROM records WHERE run_id=? AND "
            "json_extract(data_json,'$.group')='alpha') ORDER BY idempotency_key", (run_id, run_id))
    assert beta_before == beta_after and beta_receipts_before == beta_receipts_after
    after = service.record_dependencies(run_id)
    assert after["status"] == "complete" and after["requires_full_recompute"] is False
    assert sorted(n["member_count"] for n in after["dependency_graph"]["nodes"]
                  if n["kind"] == "projection") == [3, 4]
    full = tmp_path / "full"
    full.mkdir()
    full_digest = _write_plugin(full, private, v2=True)
    full_task = _write_task(full, trust, full_digest)
    assert ApplicationService(full_task).run()["records"] == 7
    assert _values(inc) == _values(full) and len(_values(inc)) == 7


def test_removing_modeled_dedup_edges_keeps_stable_plugin_identity_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    wire = {"v2": False}
    _wire(monkeypatch, wire)
    private, public = signing.generate_keypair()
    trust = tmp_path / "fixture.pub.pem"
    trust.write_bytes(public)
    folder = tmp_path / "dedup"
    folder.mkdir()
    digest = _write_plugin(folder, private)
    task = _write_task(folder, trust, digest, dedup=True, fields=True)
    service = ApplicationService(task)
    first = service.run()
    run_id = first["run_id"]
    baseline = service.record_dependencies(run_id)
    assert first["records"] == 6 and baseline["status"] == "complete"
    assert sum(n["kind"] == "dedup_key" for n in baseline["dependency_graph"]["nodes"]) == 6
    source = _alpha_source(baseline, folder, run_id)
    task = _write_task(folder, trust, digest, dedup=False, fields=True)
    service = ApplicationService(task)
    removed = service.record_dependencies(run_id)
    assert removed["status"] == "complete" and removed["requires_full_recompute"] is False
    assert not any(n["kind"] == "dedup_key" for n in removed["dependency_graph"]["nodes"])
    result = service.recompute_after_dependency_change(run_id, [source], authorization_scope="task")
    assert result["recompute_mode"] == "scoped_reprocess" and result["status"] == "succeeded"
    assert result["run_id"] == run_id
    after = service.record_dependencies(run_id)
    assert after["status"] == "complete" and not any(
        n["kind"] == "dedup_key" for n in after["dependency_graph"]["nodes"])
    full = tmp_path / "full"
    full.mkdir()
    full_digest = _write_plugin(full, private)
    full_task = _write_task(full, trust, full_digest, dedup=False, fields=True)
    assert ApplicationService(full_task).run()["status"] == "succeeded"
    assert _values(folder) == _values(full) and len(set(_values(folder))) == 6


def test_source_impact_does_not_spread_through_a_shared_rule(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNICRAWL_LOCAL_RESPONSE_OCCURRENCES", "1")
    folder = tmp_path / "two"
    folder.mkdir()
    for name, lot in (("a.json", "L-1"), ("b.json", "L-2")):
        (folder / name).write_text(json.dumps({"row": {"lot": lot, "n": 1}}), encoding="utf-8")
    task = folder / "task.json"
    task.write_text(json.dumps({
        "config_version": 2,
        "project": {"name": "source-impact", "workspace": "work", "root": "."},
        "source": {"kind": "file", "local_files": ["a.json", "b.json"]},
        "extract": {"mode": "json", "item_path": "$.row", "fields": {"lot": "$.lot", "n": "$.n"},
                    "deduplicate_by": ["lot"], "enrich": False},
        "incremental": {"skip_unchanged": False},
        "crawl": {"max_depth": 0, "max_pages": 4, "concurrency": 1},
        "outputs": {"csv": False, "jsonl": True, "xlsx": False},
    }), encoding="utf-8")
    service = ApplicationService(task)
    run_id = service.run()["run_id"]
    report = service.record_dependencies(run_id)
    rule = next(n["id"] for n in report["dependency_graph"]["nodes"] if n["kind"] == "rule")
    sources = [e["from"] for e in report["dependency_graph"]["edges"] if e["kind"] == "record_from_source"]
    assert len(service.dependency_impact(run_id, [rule])["impacted_records"]) == 2
    for source in sources:
        assert len(service.dependency_impact(run_id, [source])["impacted_records"]) == 1
