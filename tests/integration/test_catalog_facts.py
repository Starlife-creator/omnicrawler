"""Two real, distinct local application tasks; no shared state database."""
from __future__ import annotations

import hashlib
import json
import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest

from omnicrawler.cli import main
from omnicrawler.services import catalog_facts as facts
from omnicrawler.services.application_service import ApplicationService

KEYS = ["namespace", "sku", "variant", "region", "currency", "tax", "unit"]


def task(root, name, extra):
    root.mkdir()
    row = dict(zip(KEYS, ["tools", "sku-58", "green", "CN", "CNY", "included", "box"], strict=True), **extra)
    (root / "catalog.json").write_text(json.dumps([row]), encoding="utf8")
    path = root / "task.json"
    path.write_text(json.dumps({
        "project": {"name": name, "workspace": "work", "task_id": name, "root": "."},
        "source": {"kind": "file", "local_files": ["catalog.json"]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {k: {"path": k} for k in row}},
        "updates": {"identity_fields": KEYS},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf8")
    result = ApplicationService(path).run()
    assert result["status"] == "succeeded"
    return path


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *_: pytest.fail("unexpected network access"))
    return (task(tmp_path / "source", "catalog", {"maker": "Arc", "model": "E3", "price": "100"}),
            task(tmp_path / "target", "comparison", {}))


def _grant(a, b):
    fields = ["maker=7200", "model=3600", "price=60"]
    p = facts.grant(a, b, fields)
    assert p["status"] == "preview" and "Arc" not in str(p)
    return facts.grant(a, b, fields, confirm=p["confirm_sha256"])["grant_id"]


def test_public_reference_cli_and_revocation(pair, capsys, monkeypatch):
    a, b = pair

    def cli(kind, *args):
        main(["delivery", kind, "-c", str(a), *args])
        return json.loads(capsys.readouterr().out)

    args = ["--target", str(b), "--field", "model=3600", "--field", "maker=7200", "--field", "price=60"]
    preview = cli("fact-grant", *args)
    assert not list((a.parent / "work").glob("fact-*"))
    gid = cli("fact-grant", *args, "--confirm-public", preview["confirm_sha256"])["grant_id"]
    now = facts._now()
    monkeypatch.setattr(facts, "_now", lambda: now + timedelta(seconds=61))
    dbs = [p.parent / "work/state.sqlite3" for p in (a, b)]
    original = [hashlib.sha256(p.read_bytes()).digest() for p in dbs]
    result = cli("fact-use", "--target", str(b), "--grant", gid)
    assert result["values"] == {"maker": "Arc", "model": "E3"}
    assert result["needs_collection"] == ["price"]
    assert result["observed_at"] == preview["observed_at"]
    receipt = b.parent / "work" / result["receipt"]
    assert receipt.is_file() and "Arc" not in receipt.read_text(encoding="utf8")
    assert json.loads(receipt.read_bytes())["grant_id"] == gid
    assert cli("fact-revoke", "--grant", gid)["status"] == "revoked"
    assert cli("fact-revoke", "--grant", gid)["status"] == "revoked"
    assert cli("fact-use", "--target", str(b), "--grant", gid) == {"status": "unavailable"}
    assert [hashlib.sha256(p.read_bytes()).digest() for p in dbs] == original


@pytest.mark.parametrize(("field", "value"), [
    ("variant", "black"), ("currency", "USD"), ("tax", "excluded"), ("region", "US"),
    ("unit", "kg"), ("sku", "sku-59"), ("namespace", "other"), ("model", "other"),
])
def test_explicit_binding_rejects_other_context(tmp_path, field, value):
    a = task(tmp_path / "source", "catalog", {"model": "E3"})
    b = task(tmp_path / "target", "comparison", {field: value})
    with pytest.raises(ValueError):
        facts.grant(a, b, ["model=300"])


@pytest.mark.parametrize("failure", ["input", "grant", "archive", "delivery", "account", "target", "expired", "unknown"])
def test_unavailable_has_no_source_or_values(pair, failure, monkeypatch):
    a, b = pair
    gid = _grant(a, b)
    work = a.parent / "work"
    if failure == "account":
        a.write_text(json.dumps({**json.loads(a.read_bytes()), "auth": {"type": "basic"}}), encoding="utf8")
    elif failure == "input":
        (a.parent / "catalog.json").write_text("[]", encoding="utf8")
    elif failure == "target":
        (b.parent / "catalog.json").write_text("[]", encoding="utf8")
    elif failure == "grant":
        (work / f"fact-grant-{gid}.json").write_text("{}", encoding="utf8")
    elif failure == "archive":
        next((work / "raw").glob("*.json")).write_bytes(b"[]")
    elif failure == "delivery":
        (work / "output/records.jsonl").write_bytes(b"{}")
    elif failure == "expired":
        later = facts._now() + timedelta(days=2)
        monkeypatch.setattr(facts, "_now", lambda: later)
    elif failure == "unknown":
        gid = "0" * 64
    assert facts.use(a, b, gid) == {"status": "unavailable"}
    assert not list((b.parent / "work").glob("fact-*"))


def test_revoke_while_validating_blocks_receipt(pair, monkeypatch):
    a, b = pair
    gid = _grant(a, b)
    ready, resume = Event(), Event()
    original = facts._plan

    def pause(*args):
        result = original(*args)
        ready.set()
        assert resume.wait(10)
        return result

    monkeypatch.setattr(facts, "_plan", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        attempt = pool.submit(facts.use, a, b, gid)
        try:
            assert ready.wait(10)
            assert facts.revoke(a, gid)["status"] == "revoked"
        finally:
            resume.set()
        assert attempt.result() == {"status": "unavailable"}
    assert not list((b.parent / "work").glob("fact-reference-*"))


def test_new_grant_does_not_revive_old_grant(pair):
    a, b = pair
    first = _grant(a, b)
    facts.revoke(a, first)
    second = _grant(a, b)
    assert first != second
    assert facts.use(a, b, first) == {"status": "unavailable"}
    assert facts.use(a, b, second)["values"]["model"] == "E3"


def test_preview_cannot_expand_scope_and_duplicate_or_unbounded_fields_fail(pair):
    a, b = pair
    fields = ["model=120"]
    digest = facts.grant(a, b, fields)["confirm_sha256"]
    for options in (["maker=120"], ["model=121"], fields * 2, ["price=3601"], ["sku=1"], []):
        with pytest.raises(ValueError):
            facts.grant(a, b, options, confirm=digest)
    assert not list((a.parent / "work").glob("fact-*"))


def test_changed_target_run_invalidates_reference(pair):
    a, b = pair
    gid = _grant(a, b)
    ApplicationService(b).run()
    assert facts.use(a, b, gid) == {"status": "unavailable"}


def test_revoke_after_config_change(pair):
    a, b = pair
    gid = _grant(a, b)
    initial = a.read_bytes()
    a.write_bytes(b"{}")
    assert facts.revoke(a, gid)["status"] == "revoked"
    a.write_bytes(initial)
    assert facts.use(a, b, gid) == {"status": "unavailable"}
