"""Two real, distinct local application tasks; no shared state database."""
from __future__ import annotations

import hashlib
import json
import os
import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest

from omnicrawler.cli import main
from omnicrawler.services import catalog_facts as facts
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.catalog_refresh import refresh

KEYS = ["namespace", "sku", "variant", "region", "currency", "tax", "unit"]


def task(root, name, extra, *, run=True):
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
    if run:
        result = ApplicationService(path).run()
        assert result["status"] == "succeeded"
    return path


def _json_scalars(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _json_scalars(item)
    elif isinstance(value, list):
        for item in value:
            yield from _json_scalars(item)
    else:
        yield value


def multi_task(root, name, rows, *, identity=KEYS, run=True):
    root.mkdir()
    (root / "catalog.json").write_text(json.dumps(rows), encoding="utf8")
    path = root / "task.json"
    path.write_text(json.dumps({
        "project": {"name": name, "workspace": "work", "task_id": name, "root": "."},
        "source": {"kind": "file", "local_files": ["catalog.json"]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {k: {"path": k} for k in rows[0]}},
        "updates": {"identity_fields": identity},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf8")
    if run:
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

def _supplement(b, price="120", fields=None):
    c = task(b.parent.parent / "quote", "quote", {"price": price})
    options = fields or ["price=3600"]
    digest = facts.grant(c, b, options)["confirm_sha256"]
    return c, facts.grant(c, b, options, confirm=digest)["grant_id"]


def test_newer_quote_cli_preserves_each_observation(pair, monkeypatch, capsys):
    a, b = pair
    gid = _grant(a, b)
    c, other = _supplement(b)
    now = facts._now()
    monkeypatch.setattr(facts, "_now", lambda: now + timedelta(seconds=61))
    args = ["delivery", "fact-use", "-c", str(a), "--target", str(b), "--grant", gid,
            "--supplement", str(c), other]
    main(args)
    result = json.loads(capsys.readouterr().out)
    assert result["values"] == {"model": "E3", "maker": "Arc", "price": "120"}
    assert result["needs_collection"] == result["conflicts"] == []
    receipt = json.loads((b.parent / "work" / result["receipt"]).read_bytes())
    assert receipt["fields_by_grant"] == {gid: ["maker", "model"], other: ["price"]}
    for path, key, field in [(a, gid, "maker"), (c, other, "price")]:
        observed = facts._permission(path, key)["observed_at"]
        assert receipt["sources"][key]["observed_at"] == result["observed_at_by_field"][field] == observed
    assert "values" not in receipt and "Arc" not in str(receipt)
    facts.revoke(c, other)
    main(args)
    assert json.loads(capsys.readouterr().out) == {"status": "unavailable"}
    assert len(list((b.parent / "work").glob("fact-reference-*"))) == 1


def test_normalized_quote_cannot_bypass_literal_evidence(pair):
    _, b = pair
    c = task(b.parent.parent / "quote", "quote", {"price": "100.00"})
    row = json.loads((c.parent / "work/output/records.jsonl").read_bytes())
    assert row["evidence"]["price"]["raw_value"] == "100.00" and row["data"]["price"] == "100"
    with pytest.raises(ValueError):
        facts.grant(c, b, ["price=300"])


@pytest.mark.parametrize("price", ["100", "120"])
def test_live_price_requires_exact_agreement(pair, price):
    a, b = pair
    gid = _grant(a, b)
    c, other = _supplement(b, price)
    result = facts.use(a, b, gid, supplement=(c, other))
    receipt = json.loads((b.parent / "work" / result["receipt"]).read_bytes())
    assert set(receipt["sources"]) == {gid, other}
    assert receipt["fields_by_grant"][other] == []
    if price == "100":
        assert result["status"] == "referenced" and result["values"]["price"] == price
        assert result["observed_at_by_field"]["price"] == receipt["sources"][gid]["observed_at"]
    else:
        assert result["status"] == "conflict"
        assert result["values"] == {"maker": "Arc", "model": "E3"}
        assert "price" not in result["observed_at_by_field"]
        assert result["needs_collection"] == result["conflicts"] == receipt["conflicts"] == ["price"]


@pytest.mark.parametrize("failure", ["expired", "source_changed", "wrong_target", "revoked_primary",
                                     "duplicate", "scope", "older", "revoked_during_check"])
def test_price_supplement_fails_closed(pair, failure, monkeypatch, tmp_path):
    a, b = pair
    gid = _grant(a, b)
    target = task(tmp_path / "third", "third", {}) if failure == "wrong_target" else b
    c, other = _supplement(target, fields=["price=60"] if failure == "expired" else None)
    if failure == "expired":
        now = facts._now()
        monkeypatch.setattr(facts, "_now", lambda: now + timedelta(seconds=61))
    elif failure == "source_changed":
        (c.parent / "catalog.json").write_text("[]", encoding="utf8")
    elif failure == "revoked_primary":
        facts.revoke(a, gid)
    elif failure == "duplicate":
        c, other = a, gid
    elif failure == "scope":
        digest = facts.grant(a, b, ["maker=300"])["confirm_sha256"]
        gid = facts.grant(a, b, ["maker=300"], confirm=digest)["grant_id"]
    elif failure == "older":
        digest = facts.grant(a, b, ["price=3600"])["confirm_sha256"]
        gid = facts.grant(a, b, ["price=3600"], confirm=digest)["grant_id"]
        digest = facts.grant(c, b, ["price=60"])["confirm_sha256"]
        other = facts.grant(c, b, ["price=60"], confirm=digest)["grant_id"]
        now = facts._now()
        monkeypatch.setattr(facts, "_now", lambda: now + timedelta(seconds=61))
        a, c, gid, other = c, a, other, gid
    elif failure == "revoked_during_check":
        check = facts._checked

        def revoke_after_read(path, target, key):
            result = check(path, target, key)
            if key == other:
                facts.revoke(c, other)
            return result

        monkeypatch.setattr(facts, "_checked", revoke_after_read)
    assert facts.use(a, b, gid, supplement=(c, other)) == {"status": "unavailable"}
    assert not list((b.parent / "work").glob("fact-reference-*"))


def test_refresh_cli_only_runs_once_when_expired(pair, monkeypatch, capsys):
    a, b = pair
    gid = _grant(a, b)
    c = b.parent.parent / "new/task.json"

    def cli(*extra):
        main(["delivery", "fact-refresh", "-c", str(a), "--target", str(b), "--grant", gid,
              "--quote", str(c), "--price-ttl", "300", *extra])
        return json.loads(capsys.readouterr().out)

    assert cli() == {"status": "current"}
    assert not c.parent.exists()
    task(c.parent, "new", {"price": "125"}, run=False)
    now = facts._now()
    monkeypatch.setattr(facts, "_now", lambda: now + timedelta(seconds=61))
    preview = cli()
    assert preview["status"] == "preview" and not (c.parent / "work").exists()
    confirm = ["--confirm-public", preview["confirm_sha256"]]
    result = cli(*confirm)
    assert result["values"] == {"model": "E3", "maker": "Arc", "price": "125"}
    assert result["needs_collection"] == []
    receipt = json.loads((b.parent / "work" / result["receipt"]).read_bytes())
    assert receipt["refresh_sha256"] == confirm[1] and "values" not in receipt
    assert receipt["quote"]["observed_at"] == result["observed_at_by_field"]["price"]
    assert not list((c.parent / "work").glob("fact-grant-*"))
    assert cli(*confirm) == {"status": "unavailable"}
    assert len(list((b.parent / "work").glob("fact-reference-*"))) == 1


@pytest.mark.parametrize("failure", ["input", "config", "revoke", "ttl", "occupied", "stale", "bad_digest"])
def test_refresh_preflight_never_launches_after_change(pair, monkeypatch, failure):
    a, b = pair
    gid = _grant(a, b)
    c = task(b.parent.parent / "new", "new", {"price": "125"}, run=False)
    now = facts._now()
    monkeypatch.setattr(facts, "_now", lambda: now + timedelta(seconds=61))
    monkeypatch.setattr(ApplicationService, "run", lambda *_: pytest.fail("unexpected run"))
    confirm = refresh(a, b, gid, c, 300)["confirm_sha256"]
    item = c.parent / "catalog.json"
    work = c.parent / "work"
    if failure == "input":
        item.write_bytes(item.read_bytes().replace(b"125", b"126"))
    elif failure == "config":
        c.write_text(json.dumps({**json.loads(c.read_bytes()), "auth": {"type": "basic"}}), encoding="utf8")
    elif failure == "revoke":
        facts.revoke(a, gid)
    elif failure == "occupied":
        work.mkdir()
        (work / "keep").write_bytes(b"previous")
    elif failure == "stale":
        os.utime(item, (1000000000, 1000000000))
        assert refresh(a, b, gid, c, 300) == {"status": "unavailable"}
    elif failure == "bad_digest":
        confirm = "a" * 64
    assert refresh(a, b, gid, c, 301 if failure == "ttl" else 300, confirm=confirm) == {"status": "unavailable"}
    if failure == "occupied":
        assert (work / "keep").read_bytes() == b"previous"
    else:
        assert not work.exists()
    assert not list((b.parent / "work").glob("fact-reference-*"))


@pytest.mark.parametrize("change", ["revoke", "evidence", "primary", "target"])
def test_refresh_rechecks_after_run(pair, monkeypatch, change):
    a, b = pair
    gid = _grant(a, b)
    c = task(b.parent.parent / "new", "new", {"price": "125"}, run=False)
    now = facts._now()
    monkeypatch.setattr(facts, "_now", lambda: now + timedelta(seconds=61))
    confirm = refresh(a, b, gid, c, 300)["confirm_sha256"]
    original = ApplicationService.run

    def run_and_change(self):
        result = original(self)
        if change == "revoke":
            facts.revoke(a, gid)
        elif change == "evidence":
            (c.parent / "work/output/records.jsonl").write_bytes(b"{}")
        else:
            (a if change == "primary" else b).write_bytes(b"{}")
        return result

    monkeypatch.setattr(ApplicationService, "run", run_and_change)
    assert refresh(a, b, gid, c, 300, confirm=confirm) == {"status": "unavailable"}
    assert (c.parent / "work/state.sqlite3").is_file()
    assert not list((b.parent / "work").glob("fact-reference-*"))


@pytest.mark.parametrize("override", [{"unit": "kg"}, {"currency": "USD"}, {"maker": "Extra"}])
def test_refresh_requires_matching_price_only_profile(pair, monkeypatch, override):
    a, b = pair
    gid = _grant(a, b)
    c = task(b.parent.parent / "new", "new", {"price": "125", **override}, run=False)
    now = facts._now()
    monkeypatch.setattr(facts, "_now", lambda: now + timedelta(seconds=61))
    assert refresh(a, b, gid, c, 300) == {"status": "unavailable"}
    assert not (c.parent / "work").exists()


def test_multi_record_shared_facts_expire_and_quote_per_record(tmp_path, monkeypatch):
    identity = [*KEYS, "license"]
    base = ["tools", "", "green", "CN", "CNY", "included", "box", "commercial"]
    source_rows = []
    target_rows = []
    quote_rows = []
    for index in (1, 2):
        source_rows.append(dict(zip(identity, [base[0], f"sku-{index}", *base[2:]], strict=True),
                                 maker="Arc", model="E3", price=str(100 + index)))
        target_rows.append(dict(zip(identity, [base[0], f"sku-{index}", *base[2:]], strict=True)))
        quote_rows.append(dict(zip(identity, [base[0], f"sku-{index}", *base[2:]], strict=True),
                                price=str(200 + index)))
    a = multi_task(tmp_path / "source", "catalog", source_rows, identity=identity)
    b = multi_task(tmp_path / "target", "comparison", target_rows, identity=identity)
    preview = facts.grant(a, b, ["maker=7200", "model=3600", "price=60"])
    assert preview["format"] == "public-catalog-multi-v1"
    assert preview["source"]["record_count"] == 2 and "Arc" not in json.dumps(preview)
    gid = facts.grant(a, b, ["maker=7200", "model=3600", "price=60"],
                      confirm=preview["confirm_sha256"])["grant_id"]
    live = facts.use(a, b, gid)
    assert live["status"] == "referenced" and live["record_count"] == 2 and live["needs_collection"] == []
    assert sorted(record["values"]["price"] for record in live["records"]) == ["101", "102"]
    now = facts._now()
    monkeypatch.setattr(facts, "_now", lambda: now + timedelta(seconds=61))
    stale = facts.use(a, b, gid)
    assert stale["status"] == "referenced" and stale["record_count"] == 2
    assert stale["needs_collection"] == ["price"]
    assert all(record["values"] == {"maker": "Arc", "model": "E3"} for record in stale["records"])
    c = multi_task(tmp_path / "quote", "quote", quote_rows, identity=identity, run=False)
    preview2 = refresh(a, b, gid, c, 300)
    assert preview2["status"] == "preview" and preview2["format"] == "public-catalog-multi-refresh-v1"
    assert not {"201", "202"}.intersection(_json_scalars(preview2))
    assert not (c.parent / "work").exists()
    result = refresh(a, b, gid, c, 300, confirm=preview2["confirm_sha256"])
    assert result["status"] == "referenced" and result["needs_collection"] == []
    assert [record["values"] for record in result["values_by_record"]] == [
        {"maker": "Arc", "model": "E3", "price": "201"},
        {"maker": "Arc", "model": "E3", "price": "202"},
    ]
    receipt = json.loads((b.parent / "work" / result["receipt"]).read_bytes())
    assert "values_by_record" not in receipt and "values" not in receipt
    assert not {"201", "202"}.intersection(_json_scalars(receipt))
    assert receipt["refresh_sha256"] == preview2["confirm_sha256"]


@pytest.mark.parametrize(("extra_key", "first", "second"), [
    ("license", "commercial", "personal"),
    ("contract", "framework-2026", "spot-2026"),
])
def test_license_or_contract_change_is_rejected_as_other_context(tmp_path, extra_key, first, second):
    identity = [*KEYS, extra_key]
    base = ["tools", "sku-58", "green", "CN", "CNY", "included", "box"]
    a = multi_task(tmp_path / "source", "catalog", [dict(zip(identity, [*base, first], strict=True),
                                                    maker="Arc", model="E3", price="100")], identity=identity)
    b = multi_task(tmp_path / "target", "comparison", [dict(zip(identity, [*base, second], strict=True))],
                    identity=identity)
    with pytest.raises(ValueError):
        facts.grant(a, b, ["model=300"])


def test_multi_record_identity_sets_must_match_exactly(tmp_path):
    identity = [*KEYS, "license"]
    base = ["tools", "", "green", "CN", "CNY", "included", "box", "commercial"]
    a = multi_task(tmp_path / "source", "catalog", [
        dict(zip(identity, [base[0], f"sku-{index}", *base[2:]], strict=True),
             maker="Arc", model="E3", price=str(100 + index)) for index in (1, 2)
    ], identity=identity)
    b = multi_task(tmp_path / "target", "comparison", [
        dict(zip(identity, [base[0], f"sku-{index}", *base[2:]], strict=True)) for index in (1, 3)
    ], identity=identity)
    with pytest.raises(ValueError):
        facts.grant(a, b, ["model=300"])
