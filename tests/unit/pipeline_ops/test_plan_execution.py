"""Executed plan nodes bind to the compiled plan and its environment lock."""
from __future__ import annotations

from omnicrawler.pipeline_ops.plan_compiler import compile_task_plan, read_execution_plan
from omnicrawler.pipeline_ops.plan_execution import mark_plan_node, read_executed_nodes
from omnicrawler.pipeline_ops.task_ir import TaskIR
from omnicrawler.state import StateStore


def _plan():
    return compile_task_plan(TaskIR.from_mapping({
        "source": {"seeds": ["https://example.com/a"]},
        "scope": {"max_pages": 2},
        "capabilities": ["plugin"],
        "extensions": {"config_passthrough": {
            "outputs": {"exporter": "default", "plugin_exporters": ["csv-io"]},
            "plugins": {"permission_grants": {"csv-io": {"artifact_sha256": "a" * 64, "version": "1.2.0"}}},
        }},
    }))
def test_plan_lock_and_node_readback():
    plan = _plan()
    assert plan.environment_lock["engine"]["name"] == "omnicrawler"
    assert plan.environment_lock["jsonpath"]["semantics_version"] == 1
    assert plan.environment_lock["plugins"]["csv-io"] == {"artifact_sha256": "a" * 64, "version": "1.2.0"}
    assert [node["id"] for node in plan.nodes][:5] == ["discover", "fetch", "decode", "parse", "merge"]
    value = {"plan_hash": plan.plan_hash, "plan_version": 1, "max_pages": 2, "max_requests": 2,
             "mode": "standard", "nodes": [node["id"] for node in plan.nodes],
             "environment_lock": plan.environment_lock}
    readback = read_execution_plan(value)
    assert readback["nodes"] == value["nodes"] and readback["environment_lock"] == plan.environment_lock
def test_mark_plan_node_persists_hash_bound_execution(tmp_path):
    plan = _plan()
    with StateStore(tmp_path / "state.sqlite3") as state:
        run_id = state.start_run("plan-node", "fixture")
        mark_plan_node(state, run_id, plan.plan_hash, "fetch")
        mark_plan_node(state, run_id, plan.plan_hash, "parse")
        nodes = read_executed_nodes(state.conn, run_id, plan.plan_hash)
    assert [node["id"] for node in nodes] == ["fetch", "parse"]
    assert all(node["status"] == "succeeded" and node["plan_hash"] == plan.plan_hash for node in nodes)
