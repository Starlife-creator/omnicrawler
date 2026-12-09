"""A source-only, inline contract-2 pilot; never disable the OS sandbox for a test."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.core.plugin_record_batch import BatchProducer, batch_selection, decode_batch
from omnicrawler.plugins import signing
from omnicrawler.plugins.plugin_subprocess_adapter import _SubprocessSessionHost
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

PLUGIN = "fixture-record-producer"
DATASET = "parts"
ROWS = [
    {"key": "A", "data": {"sku": "0017", "title": "Blue part"}},
    {"key": "B", "data": {"sku": "B2", "title": "Red part"}},
    {"key": "A", "data": {"sku": "0017", "title": "Blue part"}},
]
MARK = "PRIVATE_FIXTURE_VALUE"


def _task(tmp_path, *, selected=True, modes=("valid",), permissions=()):
    plugin = tmp_path / "plugins_installed" / PLUGIN / "plugin.py"
    plugin.parent.mkdir(parents=True)
    metadata = {
        "name": PLUGIN,
        "version": "1.0.0",
        "api_version": 1,
        "plugin_types": ["processor"],
        "execution_mode": "subprocess",
        "permissions": list(permissions),
        "record_batch_v1": [DATASET],
    }
    plugin.write_text(
        "PLUGIN_METADATA = " + repr(metadata) + "\n"
        "def handle(operation, payload):\n"
        "    if operation != 'processor.process': return {}\n"
        "    if 'record_batch_offer' not in payload: return {'records': [{'record_type': 'legacy', 'data': {'sku': 'old'}}]}\n"
        "    rows = " + repr(ROWS) + "\n"
        "    if payload['result']['body_b64'] == 'YmFk': rows.append({'key': 'A', 'data': {'x': 'PRIVATE_FIXTURE_VALUE'}})\n"
        "    if payload['options'].get('larger'): rows.append({'key':'C', 'data':{'sku':'C3'}})\n"
        "    if payload['options'].get('changed'): rows[1] = {'key':'B','data':{'sku':'other'}}\n"
        "    return {'record_batch': {'version': 1, 'dataset': 'parts', 'rows': rows}}\n",
        encoding="utf-8",
    )
    private, public = signing.generate_keypair()
    trust = tmp_path / "fixture.pub.pem"
    trust.write_bytes(public)
    signing.sign_file(plugin, private)
    digest = hashlib.sha256(plugin.read_bytes()).hexdigest()
    files = []
    for ix, value in enumerate(modes):
        f = tmp_path / f"parts-{ix}.csv"
        f.write_bytes(value.encode())
        files.append(f.name)
    # ★ 2026-12-09：补注解只为让 fast_check 的 mypy 不再因「本次改动之外的诊断」报红；
    #   cfg 是 json.dumps 的入参，运行时形态一字未改。
    cfg: dict[str, Any] = {
        "project": {"name": "batch-trial", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": files},
        "extract": {"mode": PLUGIN, "enrich": False},
        "egress": {"enabled": False},
        "plugins": {
            "runtime_backend": "force_subprocess",
            "signature_policy": "strict",
            "paths": ["plugins_installed"],
            "enabled_market_plugins": [PLUGIN],
            "trust_public_key": str(trust),
            "permission_grants": {
                PLUGIN: {"version": "1.0.0", "artifact_sha256": digest, "permissions": list(permissions)}
            },
        },
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }
    if selected:
        cfg["extract"]["plugin_batch"] = {"version": 1, "producer": PLUGIN, "dataset": DATASET}
    task = tmp_path / "task.json"
    task.write_text(json.dumps(cfg), encoding="utf8")
    return task, digest


def _simulated_wire(monkeypatch):
    # Fixed protocol transport, not an in-process import of the signed plugin.
    calls = []

    def call(host, op, payload):
        calls.append((op, payload.get("record_batch_offer")))
        if "record_batch_offer" not in payload:
            return {"records": [{"record_type": "legacy", "data": {"sku": "old"}}]}
        rows = list(ROWS)
        if payload["options"].get("larger"):
            rows.append({"key": "C", "data": {"sku": "C3"}})
        if payload["options"].get("changed"):
            rows[1] = {"key": "B", "data": {"sku": "other"}}
        if base64.b64decode(payload["result"]["body_b64"]) == b"bad":
            rows = [*ROWS[:1], {"key": "A", "data": {"forbidden": MARK}}]
        return {"record_batch": {"version": 1, "dataset": DATASET, "rows": rows}}

    monkeypatch.setattr(_SubprocessSessionHost, "call", call)
    return calls


def _known_unsupported(state, run):
    errors = state.rows(
        "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='plugin_batch_error'", (run,)
    )
    return any(json.loads(row["payload_json"]) == {"reason": "unsupported_env"} for row in errors)


@pytest.mark.parametrize("actual", [False, True], ids=["simulated-wire", "strict-worker"])
def test_signed_selected_batch_delivers_distinct_provenance(tmp_path, monkeypatch, actual):
    task, digest = _task(tmp_path, modes=("valid", "valid"))
    if actual:
        monkeypatch.delenv("OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN", raising=False)
        monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)
    else:
        _simulated_wire(monkeypatch)
    try:
        result = ApplicationService(task).run()
    except ValueError:
        db = load_config(task).workspace / "state.sqlite3"
        with StateStore(db) as state:
            latest = state.latest_run()
            if latest is None:
                raise
            last = latest["run_id"]
            if actual and _known_unsupported(state, last):
                assert not state.rows("SELECT 1 FROM records WHERE run_id=?", (last,))
                pytest.skip("strict OS worker unavailable; no fallback execution")
        raise
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", 4, 0)
    rows = [
        json.loads(line)
        for line in Path(result["export"]["files"]["jsonl"]).read_text(encoding="utf8").splitlines()
    ]
    assert {r["data"]["sku"] for r in rows} == {"0017", "B2"}
    assert len({r["data"]["plugin_record_key"] for r in rows}) == 4
    assert len({r["source_url"] for r in rows}) == 2
    assert len({r["evidence"]["plugin_batch"]["input_sha256"] for r in rows}) == 1
    for row in rows:
        p = row["evidence"]["plugin_batch"]
        assert (p["producer"], p["version"], p["entry_sha256"], p["dataset"]) == (
            PLUGIN,
            "1.0.0",
            digest,
            DATASET,
        )
        assert p["input_sha256"] == hashlib.sha256(b"valid").hexdigest()
        assert p["run_id"] == result["run_id"] and row["data"]["plugin_record_key"] == p["slot"]
        assert row["source_url"] == "urn:omnicrawler:input:" + p["request_fingerprint"]


@pytest.mark.parametrize("actual", [False, True], ids=["simulated-wire", "strict-worker"])
def test_partial_batch_does_not_replace_good_delivery_or_leak_values(tmp_path, monkeypatch, actual):
    task, _ = _task(tmp_path, modes=("valid", "bad"))
    monkeypatch.delenv("OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN", raising=False)
    if not actual:
        _simulated_wire(monkeypatch)
    output = load_config(task).workspace / "output"
    output.mkdir(parents=True, exist_ok=True)
    target = output / "records.jsonl"
    target.write_bytes(b"previous complete delivery")
    app = ApplicationService(task)
    with pytest.raises(ValueError, match="已保留旧导出"):
        app.run()
    assert target.read_bytes() == b"previous complete delivery"
    with StateStore(load_config(task).workspace / "state.sqlite3") as state:
        run = state.latest_run()["run_id"]
        if actual and _known_unsupported(state, run):
            assert not state.rows("SELECT 1 FROM records WHERE run_id=?", (run,))
            pytest.skip("strict OS worker unavailable; old delivery preserved")
        assert len(state.rows("SELECT 1 FROM records WHERE run_id=?", (run,))) == 2
        assert state.checkpoint(run, "plugin_batch_delivery", "required")["status"] == "failed"
        for table in ("records", "errors", "stage_checkpoints"):
            assert MARK not in str(state.rows(f"SELECT * FROM {table} WHERE run_id=?", (run,)))
    with pytest.raises(ValueError, match="已保留旧导出"):
        app.export(run)
    assert target.read_bytes() == b"previous complete delivery"
    (tmp_path / "parts-1.csv").write_bytes(b"fixed")
    recovered = ApplicationService(task).run()
    assert recovered["run_id"] != run and recovered["status"] == "succeeded"
    delivery = [json.loads(line) for line in target.read_text(encoding="utf8").splitlines()]
    assert len(delivery) == len({r["data"]["plugin_record_key"] for r in delivery}) == 4
    assert all(r["evidence"]["plugin_batch"]["run_id"] == recovered["run_id"] for r in delivery)
    assert MARK not in target.read_text(encoding="utf8")


@pytest.mark.parametrize("actual", [False, True], ids=["simulated-wire", "strict-worker"])
def test_same_run_retry_three_to_two_refuses_and_protects_delivery(tmp_path, monkeypatch, actual):
    from omnicrawler.core.errors import ExtractionError
    from omnicrawler.pipeline import Pipeline

    task, _ = _task(tmp_path)
    monkeypatch.delenv("OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN", raising=False)
    if not actual:
        _simulated_wire(monkeypatch)
    raw = json.loads(task.read_text(encoding="utf8"))
    raw["extract"]["processor_options"] = {"larger": True}
    task.write_text(json.dumps(raw), encoding="utf8")
    try:
        first = ApplicationService(task).run()
    except ValueError:
        with StateStore(load_config(task).workspace / "state.sqlite3") as state:
            last = state.latest_run()
            if actual and last and _known_unsupported(state, last["run_id"]):
                pytest.skip("strict OS worker unavailable")
        raise
    run = first["run_id"]
    destination = Path(first["export"]["files"]["jsonl"])
    previous = destination.read_bytes()
    assert len(previous.splitlines()) == 3
    with Pipeline(load_config(task)) as pipe:
        (source,) = pipe.state.rows(
            "SELECT request_fingerprint,url,final_url FROM responses WHERE run_id=?", (run,)
        )
        request = CrawlRequest(source["url"], _fingerprint_pin=source["request_fingerprint"])
        from omnicrawler.sources.local_files import fetch as fetch_selected_file

        same = fetch_selected_file(pipe.config, request)
        assert same.final_url == source["final_url"]
        q = "SELECT record_id, data_json FROM records WHERE run_id=? ORDER BY record_id"
        before = pipe.state.rows(q, (run,))
        pipe._handle_result(run, same, 0, discover=False, persist_response=False)
        assert pipe.state.rows(q, (run,)) == before and len(before) == 3
    for options in ({}, {"larger": True, "changed": True}):
        raw["extract"]["processor_options"] = options
        task.write_text(json.dumps(raw), encoding="utf8")
        with Pipeline(load_config(task)) as pipe:
            with pytest.raises(ExtractionError, match="batch_rejected"):
                pipe._handle_result(run, same, 0, discover=False, persist_response=False)
            assert pipe.state.rows(q, (run,)) == before
    with pytest.raises(ValueError, match="已保留旧导出"):
        ApplicationService(task).export(run)
    assert destination.read_bytes() == previous


def test_interrupted_before_first_response_stays_blocked_with_selection_removed(tmp_path, monkeypatch):
    from omnicrawler.pipeline import Pipeline

    task, _ = _task(tmp_path)
    cfg = load_config(task)
    out = cfg.workspace / "output" / "records.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"previous")
    with Pipeline(cfg) as pipe:

        def stop(*args):
            raise KeyboardInterrupt

        monkeypatch.setattr(type(pipe.registry), "bind_plugin_run", stop)
        with pytest.raises(KeyboardInterrupt):
            pipe.run()
        run = pipe.state.latest_run()["run_id"]
        assert not pipe.state.rows("SELECT 1 FROM responses WHERE run_id=?", (run,))
        assert pipe.state.checkpoint(run, "plugin_batch_delivery", "required")["status"] == "pending"
    raw = json.loads(task.read_text(encoding="utf8"))
    raw["extract"].pop("plugin_batch")
    task.write_text(json.dumps(raw), encoding="utf8")
    app = ApplicationService(task)
    with pytest.raises(ValueError, match="已保留旧导出"):
        app.export(run)
    with pytest.raises(ValueError, match="指定运行 ID"):
        app.export()
    assert out.read_bytes() == b"previous"


def test_disabled_negotiation_keeps_legacy_processor(tmp_path, monkeypatch):
    task, _ = _task(tmp_path, selected=False)
    calls = _simulated_wire(monkeypatch)
    result = ApplicationService(task).run()
    rows = [
        json.loads(r)
        for r in Path(result["export"]["files"]["jsonl"]).read_text(encoding="utf8").splitlines()
    ]
    assert [r["record_type"] for r in rows] == ["legacy"]
    assert all(offer is None for op, offer in calls)


def test_record_writing_producer_is_refused_before_worker_call(tmp_path, monkeypatch):
    task, _ = _task(tmp_path, permissions=("records:write",))
    calls = _simulated_wire(monkeypatch)
    with pytest.raises(ValueError, match="已保留旧导出"):
        ApplicationService(task).run()
    assert calls == []


@pytest.mark.parametrize(
    "case", ["mixed", "path", "claimed-source", "conflict", "bool-version", "nested", "too-many", "oversize"]
)
def test_invalid_batch_has_only_an_opaque_reason(case):
    request = CrawlRequest("file:///fixture.input")
    response = FetchResult(request, request.url, 200, {}, b"owned", 0)
    # ★ 2026-12-09：下面**故意**构造类型不合法的批次（混合键、路径、布尔版本号……），
    #   所以容器必须按 Any 声明，否则 mypy 会把这些故意为之的越界赋值当成错误。
    batch: dict[str, Any] = {"version": 1, "dataset": DATASET, "rows": list(ROWS)}
    envelope: dict[str, Any] = {"record_batch": batch}
    if case == "mixed":
        envelope["records"] = []
    if case == "path":
        envelope["artifact_path"] = MARK
    if case == "claimed-source":
        batch["rows"] = [{"key": "A", "data": {}, "source_url": MARK}]
    if case == "conflict":
        batch["rows"].append({"key": "A", "data": {"info": MARK}})
    if case == "bool-version":
        batch["version"] = True
    if case == "too-many":
        batch["rows"] = ROWS * 170
    if case == "oversize":
        batch["rows"] = [{"key": "A", "data": {"x": "x" * 1_048_576}}]
    if case == "nested":
        nested: list[Any] = []
        for _ in range(15):
            nested = [nested]
        batch["rows"] = [{"key": "A", "data": {"x": nested}}]
    with pytest.raises(ValueError, match="E_CONTRACT") as exc:
        decode_batch(envelope, BatchProducer(PLUGIN, "1.0.0", "a" * 64, (DATASET,)), DATASET, response, "r")
    assert MARK not in str(exc.value)


def test_mismatched_task_producer_and_boolean_version_are_not_opt_in():
    assert batch_selection({}) is None
    for mode, version in (("other", 1), (PLUGIN, True)):
        with pytest.raises(ValueError, match="extract.plugin_batch"):
            batch_selection(
                {"mode": mode, "plugin_batch": {"version": version, "producer": PLUGIN, "dataset": DATASET}}
            )
