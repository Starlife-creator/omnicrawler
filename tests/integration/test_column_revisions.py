"""One explicit accepted JSON cell, immutable receipts and no change to ordinary delivery."""
from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.services.column_preview import preview_column
from omnicrawler.services.workspace import WorkspaceManager
from omnicrawler.state.state_store import StateStore

from .test_column_preview import prepare, snapshot


def _read(f, sql, params=()):
    with closing(sqlite3.connect(f["db"].as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        return db.execute(sql, params).fetchall()


def _original(f):
    tables = ("runs", "records", "responses", "stage_checkpoints", "record_edits", "audit_events",
              "export_commits", "quality_stats", "record_versions", "semantic_changes", "entity_observations")
    return ({table: _read(f, f"SELECT * FROM {table} ORDER BY rowid") for table in tables},
            snapshot(f["db"].parent / "output"), snapshot(f["db"].parent / "raw"))


def _legacy(f):
    # Simulate an additive-upgrade v2 workspace. Only touches this fixture's temporary SQLite database.
    with closing(sqlite3.connect(f["db"])) as db, db:
        db.execute("DROP TABLE IF EXISTS column_revisions")
    assert _read(f, "PRAGMA user_version") == [(2,)]


def _cell(f, *, path="new", field="price", key='"001"'):
    args = dict(run_id=f["run"], record_id=f["ids"][key], field=field, json_path=path)
    preview = preview_column(load_config(f["config"]), **args)
    assert preview["status"] == "preview", preview
    row = next(row for row in preview["candidates"] if row["record_id"] == args["record_id"])
    return {**args, "confirm": row["confirm_token"], "reason": "改正映射"}


def _invoke(f, args, capsys):
    capsys.readouterr()
    main(["delivery", "column-accept", "-c", str(f["config"]), *[
        item for key, value in args.items() for item in ("--" + key.replace("_", "-"), value)
    ]])
    return json.loads(capsys.readouterr().out)


def _show(f, args, revision, capsys):
    before = snapshot(f["db"].parent)
    capsys.readouterr()
    main(["delivery", "column-show", "-c", str(f["config"]), "--run-id", args["run_id"],
          "--record-id", args["record_id"], "--revision", revision])
    assert snapshot(f["db"].parent) == before
    return json.loads(capsys.readouterr().out)


def test_v2_additive_upgrade_preserves_business_rows(tmp_path):
    f = prepare(tmp_path)
    _legacy(f)
    before = _original(f)
    for _ in range(2):
        with StateStore(f["db"]) as state:
            assert state.conn.execute("SELECT COUNT(*) FROM column_revisions").fetchone()[0] == 0
    assert _original(f) == before


@pytest.mark.parametrize("case", ["missing", "fake", "wrong_row", "wrong_path", "wrong_run", "old_token",
                                  "empty_reason", "long_reason", "unsafe_reason", "expired", "future"])
def test_rejected_accept_never_creates_table_or_files(tmp_path, capsys, case, monkeypatch):
    from omnicrawler.services import column_revisions as revisions

    f = prepare(tmp_path)
    args = _cell(f)
    if case == "old_token":
        with StateStore(f["db"]) as state:
            state.edit_record(args["record_id"], "label", "manual")
    _legacy(f)
    if case == "missing":
        del args["confirm"]
    elif case == "fake":
        args["confirm"] = "0" * 64
    elif case == "wrong_row":
        args["record_id"] = f["ids"]["1"]
    elif case == "wrong_path":
        args["json_path"] = "label"
    elif case == "wrong_run":
        args["run_id"] = "0" * 32
    elif case == "empty_reason":
        args["reason"] = " "
    elif case == "long_reason":
        args["reason"] = "a" * 513
    elif case == "unsafe_reason":
        args["reason"] = "https://example.invalid/?token=do-not-store"
    elif case == "expired":
        f["archive"].unlink()
    elif case == "future":
        with closing(sqlite3.connect(f["db"])) as db, db:
            db.execute("PRAGMA user_version=9999")
    before = snapshot(tmp_path)
    connect = sqlite3.connect

    def only_immutable(database, *params, **kwargs):
        if not kwargs.get("uri") or not str(database).endswith("?mode=ro&immutable=1"):
            pytest.fail("invalid confirmation attempted a writable connection")
        return connect(database, *params, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", only_immutable)
    monkeypatch.setattr(revisions, "database_lease", lambda *_args: pytest.fail("invalid confirmation got a lease"))
    if case == "missing":
        with pytest.raises(SystemExit) as err:
            _invoke(f, args, capsys)
        assert err.value.code != 0
    else:
        assert _invoke(f, args, capsys)["status"] == "blocked"
    assert snapshot(tmp_path) == before
    assert not _read(f, "SELECT name FROM sqlite_master WHERE name='column_revisions'")


@pytest.mark.parametrize(("field", "key", "value"), [
    ("price", '"001"', "1.20"), ("new_price", '"1"', None), ("price", "1", False), ("price", "true", 0),
])
def test_accept_exactly_one_cell_redeliver_never(tmp_path, capsys, field, key, value):
    f = prepare(tmp_path)
    _legacy(f)
    before = _original(f)
    args = _cell(f, field=field, key=key)
    assert not _read(f, "SELECT name FROM sqlite_master WHERE name='column_revisions'")
    accepted = _invoke(f, args, capsys)
    assert accepted["status"] == "accepted" and accepted["published"] is False
    revision = accepted["revision_id"]
    receipt_bytes = snapshot(tmp_path)
    replay = _invoke(f, args, capsys)
    assert replay["status"] == "already_accepted" and replay["revision_id"] == revision
    assert snapshot(tmp_path) == receipt_bytes
    shown = _show(f, args, revision, capsys)
    assert shown["status"] == "accepted" and shown["record_id"] == args["record_id"]
    assert shown["field"] == field and shown["before_present"] is (field == "price")
    assert shown["after_present"] is True and json.dumps(shown["after"]) == json.dumps(value)
    stored = _read(f, "SELECT * FROM column_revisions")
    assert len(stored) == 1 and not any(
        text in stored[0] for text in ("1.20", "old", "same-label-not-the-key", "改正映射")
    )
    assert "file://" not in repr(stored)
    assert _original(f) == before


def test_same_parent_two_different_proposals_exactly_one_commit(tmp_path, monkeypatch):
    from omnicrawler.services import column_revisions as revisions

    f = prepare(tmp_path)
    first, second = _cell(f), _cell(f, path="label")
    assert first["confirm"] != second["confirm"]
    barrier = Barrier(2)
    lease = revisions.database_lease

    def after_preflight(database):
        barrier.wait(timeout=10)
        return lease(database)

    monkeypatch.setattr(revisions, "database_lease", after_preflight)

    def accept(params):
        return revisions.accept_column(load_config(f["config"]), **params)

    before = _original(f)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(accept, (first, second)))
    assert sorted(item["status"] for item in results) == ["accepted", "blocked"]
    assert len(_read(f, "SELECT * FROM column_revisions")) == 1
    assert _original(f) == before


def test_non_target_edits_before_and_after_acceptance(tmp_path, capsys):
    f = prepare(tmp_path)
    with StateStore(f["db"]) as store:
        store.edit_record(f["ids"]['"001"'], "label", "first correction")
    args = _cell(f)
    revision = _invoke(f, args, capsys)["revision_id"]
    with StateStore(f["db"]) as store:
        store.edit_record(args["record_id"], "label", "second correction")
    shown = _show(f, args, revision, capsys)
    assert shown["status"] == "accepted" and shown["base_changed_unrelated"] is True
    assert shown["after"] == "1.20" and "second correction" not in json.dumps(shown)
    assert _read(f, "SELECT json_extract(data_json,'$.label'),json_extract(data_json,'$.price') "
                    "FROM records WHERE record_id=?", (args["record_id"],)) == [("second correction", "old")]
    alternative = _cell(f, path="label")
    assert _invoke(f, alternative, capsys)["status"] == "blocked"


@pytest.mark.parametrize("expired", ["raw", "records", "manual_target", "mismatched_record"])
def test_history_is_hash_only_if_material_or_target_unavailable(tmp_path, capsys, expired):
    from omnicrawler.services.retention import (
        DatabaseRetentionPlan,
        RetentionCandidate,
        apply_database_retention,
        apply_retention,
    )

    f = prepare(tmp_path)
    args = _cell(f)
    revision = _invoke(f, args, capsys)["revision_id"]
    if expired == "raw":
        apply_retention(load_config(f["config"]), [RetentionCandidate("raw", f["archive"], 1.0, f["archive"].stat().st_size)])
    elif expired == "records":
        apply_database_retention(load_config(f["config"]), [
            DatabaseRetentionPlan("records", "records", "created_at", 0, "2999-01-01", 4),
        ])
    elif expired == "manual_target":
        with StateStore(f["db"]) as store:
            store.edit_record(args["record_id"], "price", "manual")
    else:
        args["record_id"] = f["ids"]["1"]
    report = _show(f, args, revision, capsys)
    assert report["status"] == ("blocked" if expired == "mismatched_record" else "expired")
    assert "after" not in report and "before" not in report
    assert "1.20" not in json.dumps(report) and len(_read(f, "SELECT * FROM column_revisions")) == 1


def test_no_update_delete_or_replace_and_workspace_snapshot_restore(tmp_path, capsys):
    f = prepare(tmp_path)
    manager = WorkspaceManager(load_config(f["config"]))
    snapshot_before = manager.snapshot("before synthetic acceptance")
    args = _cell(f)
    accepted = _invoke(f, args, capsys)
    revision = accepted["revision_id"]
    for sql in ("UPDATE column_revisions SET field_name='wrong'", "DELETE FROM column_revisions",
                "INSERT OR REPLACE INTO column_revisions SELECT * FROM column_revisions"):
        with closing(sqlite3.connect(f["db"])) as db, db, pytest.raises(sqlite3.IntegrityError):
            db.execute(sql)
    restore = manager.rollback(snapshot_before)
    assert not _read(f, "SELECT * FROM column_revisions")
    manager.rollback(Path(restore["rollback_snapshot"]))
    assert _show(f, args, revision, capsys)["after"] == "1.20"


def test_missing_workspace_never_creates_a_new_database(tmp_path, capsys):
    f = prepare(tmp_path)
    args = _cell(f)
    task = json.loads(f["config"].read_text(encoding="utf-8"))
    task["project"]["workspace"] = "not-present"
    f["config"].write_text(json.dumps(task), encoding="utf-8")
    before = snapshot(tmp_path)
    assert _invoke(f, args, capsys)["status"] == "blocked"
    assert not (tmp_path / "not-present").exists()
    assert snapshot(tmp_path) == before


def test_preflight_is_not_authority_for_a_later_writer(tmp_path, capsys, monkeypatch):
    from omnicrawler.services import column_revisions as revisions

    f = prepare(tmp_path)
    args = _cell(f)
    _legacy(f)
    original = revisions.database_lease

    def replace_between_preflight_and_transaction(database):
        f["archive"].write_bytes(f["archive"].read_bytes() + b" ")
        return original(database)

    monkeypatch.setattr(revisions, "database_lease", replace_between_preflight_and_transaction)
    assert _invoke(f, args, capsys)["status"] == "blocked"
    assert not _read(f, "SELECT name FROM sqlite_master WHERE name='column_revisions'")


def test_atomic_migration_and_decision_rollback_on_insert_fault(tmp_path, capsys, monkeypatch):
    from omnicrawler.services import column_revisions as revisions

    f = prepare(tmp_path)
    args = _cell(f)
    _legacy(f)
    before = _original(f)
    with monkeypatch.context() as patch:
        patch.setattr(revisions, "COLUMN_REVISION_DDL", (*revisions.COLUMN_REVISION_DDL,
                      "CREATE TRIGGER fail_revision AFTER INSERT ON column_revisions "
                      "BEGIN SELECT RAISE(ABORT, 'synthetic fault'); END;"))
        assert _invoke(f, args, capsys)["status"] == "blocked"
        assert not _read(f, "SELECT name FROM sqlite_master WHERE name='column_revisions'")
        assert _original(f) == before
    assert _invoke(f, args, capsys)["status"] == "accepted"
    assert _original(f) == before


def test_explicit_decisions_keep_default_export_fingerprint_and_prior_history(tmp_path, capsys):
    f = prepare(tmp_path)
    first = _cell(f)
    second = _cell(f, key="1")
    with StateStore(f["db"]) as store:
        fingerprint = store.export_input_digest(f["run"])
    before = _original(f)
    revision = _invoke(f, first, capsys)["revision_id"]
    assert _invoke(f, second, capsys)["status"] == "accepted"
    assert _invoke(f, {**first, "reason": "另一理由"}, capsys)["status"] == "blocked"
    assert _show(f, first, revision, capsys)["after"] == "1.20"
    assert len(_read(f, "SELECT * FROM column_revisions")) == 2
    with StateStore(f["db"]) as store:
        assert store.export_input_digest(f["run"]) == fingerprint
    assert _original(f) == before


def test_real_stable_record_identity_keeps_original_digest_and_distinct_keys(tmp_path, capsys):
    from omnicrawler.core.models import CrawlRequest, ExtractedRecord
    from omnicrawler.core.record_storage_identity import storage_identity
    from omnicrawler.services.application_service import ApplicationService

    source = tmp_path / "input.json"
    source.write_text('[{"sku":"A","barcode":"001","label":"item","old":"old","new":5}]', encoding="utf-8")
    config = tmp_path / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "stable", "task_id": "stable-identity", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "deduplicate_by": ["barcode"], "unique_by": ["label"],
                    "fields": {name: {"path": "old" if name == "price" else name}
                               for name in ("sku", "barcode", "label", "price")}},
        "updates": {"enabled": True, "identity_fields": ["sku"]},
        "incremental": {"archive_raw": True},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }), encoding="utf-8")
    run = ApplicationService(config).run()
    assert run["status"] == "succeeded"
    f = {"config": config, "run": run["run_id"], "db": tmp_path / "work" / "state.sqlite3"}
    rid, raw = _read(f, "SELECT record_id,data_json FROM records")[0]
    f["ids"] = {"stable": rid}

    def stable(data):
        record = ExtractedRecord(source.as_uri(), "json_item", data)
        return storage_identity(f["run"], CrawlRequest(source.as_uri()), record, 0, ("barcode",))

    assert stable(json.loads(raw)) == (rid, True)
    assert stable({**json.loads(raw), "price": 5})[0] != rid
    for protected in ("sku", "barcode", "label"):
        result = preview_column(load_config(config), run_id=f["run"], record_id=rid, field=protected, json_path="new")
        assert result["status"] == "blocked"
    before = _original(f)
    args = _cell(f, key="stable")
    revision = _invoke(f, args, capsys)["revision_id"]
    assert _show(f, args, revision, capsys)["after"] == 5
    assert _original(f) == before
    with StateStore(f["db"]) as state:
        state.edit_record(rid, "barcode", "002")
    assert _show(f, args, revision, capsys)["status"] == "expired"


@pytest.mark.parametrize("sibling", ["edited_price", "one_row_expired", "duplicate_key"])
def test_confirmed_cell_readback_is_local_but_source_keys_remain_unambiguous(tmp_path, capsys, sibling):
    f = prepare(tmp_path)
    args = _cell(f)
    revision = _invoke(f, args, capsys)["revision_id"]
    other = f["ids"]["1"]
    if sibling == "edited_price":
        with StateStore(f["db"]) as store:
            store.edit_record(other, "price", "manual sibling value")
    else:
        with closing(sqlite3.connect(f["db"])) as db, db:
            if sibling == "one_row_expired":
                db.execute("DELETE FROM records WHERE record_id=?", (other,))
            else:
                db.execute("UPDATE records SET data_json=json_set(data_json,'$.sku','001') WHERE record_id=?", (other,))
    group = preview_column(load_config(f["config"]), run_id=f["run"], record_id=args["record_id"],
                           field="price", json_path="new")
    assert group["status"] == "blocked"  # first confirmation still needs the whole intact source
    shown = _show(f, args, revision, capsys)
    if sibling == "duplicate_key":
        assert shown["status"] == "expired" and "after" not in shown
    else:
        assert shown["status"] == "accepted" and shown["after"] == "1.20"
        assert "manual sibling value" not in json.dumps(shown)
        assert _invoke(f, args, capsys)["status"] == "already_accepted"


def _private_source(tmp_path):
    from omnicrawler.services.application_service import ApplicationService

    # Explicit markers, NOT personal data. The literal dotted key is deliberately public.
    sample = {"sku": "A", "unit.price": 5, "unit": {"price": "SYNTHETIC-PRIVATE", "name": "public"},
              "tiers": [{"amount": "SYNTHETIC-PRIVATE"}], "outer": {"note": "SYNTHETIC-PRIVATE", "other": 2}}
    (tmp_path / "input.json").write_text(json.dumps([sample]), encoding="utf-8")
    config = tmp_path / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "private alias", "task_id": "privacy-fixture", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {
            "sku": "sku", "hinted": {"paths": ["missing", "$.unit.price"], "sensitive_type": "email"},
            "alias": "unit.price", "grouped": {"path": "tiers[*].amount", "all": True}, "container": "outer",
        }},
        "updates": {"enabled": True, "identity_fields": ["sku"]},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False, "privacy": {"rules": [
            {"path": ["grouped"], "action": "remove"}, {"path": ["container", "note"], "action": "mask"},
        ]}},
    }), encoding="utf-8")
    run = ApplicationService(config).run()
    assert run["status"] == "succeeded"
    f = {"config": config, "run": run["run_id"], "db": tmp_path / "work" / "state.sqlite3"}
    f["ids"] = {"only": _read(f, "SELECT record_id FROM records")[0][0]}
    return f


@pytest.mark.parametrize(("field", "path"), [
    ("extra", "unit.price"), ("extra", "$['unit'].price"), ("extra", "tiers[0].amount"),
    ("extra", "$.tiers.0.amount"), ("extra", "outer.note"), ("alias", "unit.name"),
])
def test_protected_source_never_leaks_under_an_alias(tmp_path, capsys, field, path):
    f = _private_source(tmp_path)
    args = dict(run_id=f["run"], record_id=f["ids"]["only"], field=field, json_path=path)
    before = snapshot(tmp_path)
    report = preview_column(load_config(f["config"]), **args)
    assert report["status"] == "blocked" and report["candidates"] == []
    attempted = _invoke(f, {**args, "confirm": "0" * 64, "reason": "核对"}, capsys)
    assert attempted["status"] == "blocked"
    assert "SYNTHETIC-PRIVATE" not in json.dumps([report, attempted])
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize(("path", "expected"), [("$['unit.price']", 5), ("unit.name", "public"), ("outer.other", 2)])
def test_compatible_scalar_paths_round_trip_and_review_respects_new_mask(tmp_path, capsys, path, expected):
    f = _private_source(tmp_path)
    args = _cell(f, field="extra", path=path, key="only")
    receipt = _invoke(f, args, capsys)
    assert receipt["status"] == "accepted"
    shown = _show(f, args, receipt["revision_id"], capsys)
    assert shown["after"] == expected and "SYNTHETIC-PRIVATE" not in json.dumps(shown)
    task = json.loads(f["config"].read_text(encoding="utf-8"))
    task["extract"]["fields"]["new_mask"] = {"path": path, "sensitive_type": "email"}
    f["config"].write_text(json.dumps(task), encoding="utf-8")
    hidden = _show(f, args, receipt["revision_id"], capsys)
    assert hidden["status"] == "expired" and "after" not in hidden and "before" not in hidden


def test_no_confirmation_token_for_unsupported_field_or_path_lengths(tmp_path):
    f = prepare(tmp_path)
    for field, path in (("x" * 129, "new"), ("extra", "new" + "." * 260)):
        report = preview_column(load_config(f["config"]), run_id=f["run"], record_id=f["ids"]["1"],
                                field=field, json_path=path)
        assert report["status"] == "blocked" and report["candidates"] == []
