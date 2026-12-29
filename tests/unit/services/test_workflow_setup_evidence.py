from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.services import workflow_diagnostics
from omnicrawler.templates.capture import config_digest

_RUN_ID = "inert-known-run"
_PLAN = {"plan_hash": "7" * 64, "mode": "standard", "plan_version": 1, "max_pages": 1, "max_requests": 1}


class _Rows:
    def __init__(self, *rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class _ReadOnlyWorkflowConnection:
    """A small interface double; no SQLite file or runtime task is created."""

    row_factory = None

    def __init__(self, raw_setup, oversized):
        self.raw_setup = raw_setup
        self.oversized = oversized
        self.closed = False
        self.setup_query_bound = None

    def execute(self, sql, params=()):
        if sql == "BEGIN":
            return _Rows()
        if "FROM sqlite_master" in sql:
            return _Rows((1,))
        if "FROM runs r JOIN run_identities" in sql:
            assert list(params) == ["id:owned-task", _RUN_ID]
            return _Rows({"run_id": _RUN_ID, "status": "failed", "started_at": "2026-12-17T00:00:00Z",
                          "finished_at": "2026-12-17T00:00:01Z"})
        if "GROUP BY stage,status" in sql:
            assert params == (_RUN_ID,)
            return _Rows({"stage": "fetch", "status": "succeeded", "observations": 1,
                          "first_observed_at": "a", "last_observed_at": "b"})
        if "GROUP BY stage,error_type" in sql:
            assert params == (_RUN_ID,)
            return _Rows({"stage": "setup", "error_type": "PermissionError", "total": 1})
        if "json_extract(payload_json,'$.attempts')" in sql:
            assert params == (_RUN_ID,)
            return _Rows((1,))
        if "LIKE 'step:%'" in sql:
            assert params == (_RUN_ID,)
            return _Rows({"stage": "fetch", "status": "succeeded", "payload_json": b'{"response_bytes":3}'})
        if sql.startswith("SELECT COUNT(*) FROM records") or sql.startswith("SELECT COUNT(*) FROM responses"):
            assert params == (_RUN_ID,)
            return _Rows([0])
        if "stage='setup' AND idempotency_key='setup'" in sql:
            if "length(CAST(payload_json AS BLOB)) <= ?" in sql:
                self.setup_query_bound, identity = params
                assert identity == _RUN_ID
                if self.oversized:
                    return _Rows((None,))  # SQLite rejected the envelope; no large bytes are fabricated.
            else:
                assert params == (_RUN_ID,)
            return _Rows() if self.raw_setup is None else _Rows((self.raw_setup,))
        pytest.fail("unexpected diagnostic query")

    def close(self):
        self.closed = True


@pytest.mark.parametrize(
    ("case", "config_match", "setup_evidence", "show_plan"),
    [
        ("missing", "unknown", "missing", False),
        ("legacy_unbound", "unknown", "unavailable", True),
        ("invalid_json", "unknown", "unavailable", False),
        ("invalid_shape", "unknown", "unavailable", False),
        ("invalid_digest", "unknown", "unavailable", True),
        ("oversize", "unknown", "unavailable", False),
        ("matching", "matching", "config_digest_recorded", True),
        ("stale", "stale", "config_digest_recorded", True),
    ],
)
def test_bad_setup_stays_unknown_without_losing_actual_failures(tmp_path, monkeypatch, case, config_match,
                                                               setup_evidence, show_plan):
    config = AppConfig(tmp_path / "config.yaml", tmp_path,
                       {"project": {"name": "owned", "task_id": "owned-task"}}, tmp_path)
    good = config_digest(config)
    raw_setup = {
        "missing": None,
        "legacy_unbound": json.dumps({"execution_plan": _PLAN}),
        "invalid_json": '{"config_sha256":',
        "invalid_shape": '[{"config_sha256":"legacy"}]',
        "invalid_digest": json.dumps({"config_sha256": "legacy", "execution_plan": _PLAN}),
        "oversize": json.dumps({"config_sha256": good, "execution_plan": _PLAN}),
        "matching": json.dumps({"config_sha256": good, "execution_plan": _PLAN}),
        "stale": json.dumps({"config_sha256": "0" * 64, "execution_plan": _PLAN}),
    }[case]
    connection = _ReadOnlyWorkflowConnection(raw_setup.encode() if raw_setup else None, case == "oversize")
    database = tmp_path / "state.sqlite3"
    ordinary_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda p: p == database or ordinary_is_file(p))

    # Keep the read-only actual call visible without ever opening a database.
    def connect_readonly(location, *, uri, timeout):
        assert uri is True and timeout == 2 and location == database.as_uri() + "?mode=ro"
        return connection

    monkeypatch.setattr(workflow_diagnostics.sqlite3, "connect", connect_readonly)
    result = workflow_diagnostics.read_runtime(config, run_id=_RUN_ID)
    assert result["status"] == "failed" and result["run_id"] == _RUN_ID
    assert result["config_match"] == config_match and result["setup_evidence"] == setup_evidence
    assert result.get("execution_plan") == (_PLAN if show_plan else None)
    assert result["steps"] == [{"stage": "fetch", "status": "succeeded", "response_bytes": 3}]
    failed = next(item for item in result["stages"] if item["stage"] == "setup")
    assert failed["status"] == "failed" and failed["error_types"] == {"PermissionError": 1}
    assert connection.setup_query_bound == 1024 * 1024 and connection.closed
