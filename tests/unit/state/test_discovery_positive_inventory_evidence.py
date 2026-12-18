import json
import sqlite3
from contextlib import closing
from threading import RLock

from omnicrawler.state.schema import SCHEMA
from omnicrawler.state.state_store_discovery import DiscoveryMixin


class _LocalCoverage(DiscoveryMixin):
    def __init__(self, conn):
        self.conn = conn
        self._lock = RLock()
        self._browser_selection = None

    @staticmethod
    def _require_run_id(run_id):
        assert run_id in ("1" * 32, "2" * 32)


def test_positive_inventory_requires_a_same_parent_same_run_edge_to_claim_exhaustion():
    run, another_run = "1" * 32, "2" * 32
    parent, another_parent, child, other_child = (c * 64 for c in "abcd")
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO runs(run_id,project_name,config_path,started_at,status) VALUES (?,'owned','synthetic','t','running')",
                       [(run,), (another_run,)])
        store = _LocalCoverage(db)

        def put(owner, stage, key, status, payload):
            db.execute("INSERT INTO stage_checkpoints VALUES (?,?,?,?,?,?)",
                       (owner, stage, key, status, json.dumps(payload), "t"))

        def edge(parent_key, child_key):
            return {"fingerprint": child_key, "parent_fingerprint": parent_key, "decision": "duplicate"}

        put(run, "discover", f"step:{parent}", "succeeded", {})
        put(run, "discovery_inventory", parent, "recorded", {"observed_edges": 1})
        store.save_discovery_edges(another_run, parent, [edge(parent, child)])
        store.save_discovery_edges(run, another_parent, [edge(another_parent, child)])
        put(run, "discovery_edge", f"{parent}:{other_child}", "duplicate", edge(another_parent, other_child))
        report = store.discovery_coverage(run)
        assert report["site_coverage"] == "unknown"

        db.execute("INSERT INTO frontier(fingerprint,url,method,headers_json,kind,meta_json,created_at,updated_at) "
                   "VALUES (?,'https://owned.invalid/','GET','{}','page','{}','t','t')", (child,))
        assert store.discovery_coverage(run)["observed_traversal"] == "partial"
        db.execute("DELETE FROM frontier")
        saved = {"coverage": {"run_id": run, "observed_traversal": "observed_paths_exhausted"}}
        db.execute("UPDATE runs SET summary_json=?,finished_at='t' WHERE run_id=?", (json.dumps(saved), run))
        assert store.discovery_coverage(run)["coverage_at_run_end"]["observed_traversal"] == "observed_paths_exhausted"

        store.save_discovery_edges(run, parent, [])
        assert store.discovery_coverage(run)["observed_traversal"] == "observed_paths_exhausted"
        repeated = edge(parent, child)
        store.save_discovery_edges(run, parent, [repeated, repeated])
        assert store.discovery_coverage(run)["observed_traversal"] == "observed_paths_exhausted"
        assert report["observed_traversal"] == "unknown"
        assert report["unrecorded_discovery_steps"] == 1
