"""Real provider/accounting/egress, synthetic task and in-memory DNS + final HTTP only."""

from __future__ import annotations

import io
import json
import socket
import urllib.error
import urllib.request
from email.message import Message
from types import SimpleNamespace
from urllib.response import addinfourl

import pytest

from omnicrawler.services import repair_workflow as workflow
from omnicrawler.services.ai_providers import OpenAICompatibleProvider
from tests.unit.services.test_deadline_review import _NEW, _RIGHT, _WRONG, _annotation, _inputs, _write


@pytest.fixture
def wire(tmp_path, monkeypatch):
    kw, settings = _inputs(tmp_path)
    config = kw["config_path"]
    side_path = tmp_path / "work/ai_config.json"
    task = json.loads(config.read_bytes())
    task["egress"] = {
        "allowed_domains": ["budget-test.invalid"],
        "allowed_schemes": ["https"],
        "allowed_ports": [443],
    }
    fixture = SimpleNamespace(
        kw=kw,
        task=task,
        side=json.loads(side_path.read_bytes()),
        side_path=side_path,
        dns=[],
        sent=[],
        waits=[],
        provider=[],
        fail=False,
        usage={"prompt_tokens": 47, "completion_tokens": 21, "total_tokens": 68},
        settings=settings,
    )

    def dns(host, port, *args, **kwargs):
        fixture.dns.append(host)
        assert host == "budget-test.invalid"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    def transport(self, request, *args, **kwargs):
        assert request.full_url == "https://budget-test.invalid/chat/completions"
        assert not any(
            k.lower() in ("authorization", "cookie", "proxy-authorization") for k, v in request.header_items()
        )
        fixture.sent.append(request.data)
        if fixture.fail:
            raise urllib.error.HTTPError(
                request.full_url, 503, "synthetic", Message(), io.BytesIO(b"untrusted-error-body")
            )
        reply = json.dumps({"rule_type": "css", "selector": _NEW})
        body = json.dumps(
            {
                "choices": [{"message": {"content": reply}}],
                "usage": fixture.usage,
            }
        ).encode()
        return addinfourl(io.BytesIO(body), Message(), request.full_url, 200)

    def setup():
        _write(config, task)
        _write(side_path, fixture.side)
        return _annotation(kw)

    def run(annotation=None):
        return workflow.execute(
            "preview", **kw, deadline_annotation=str(annotation or setup()), generate=True
        )

    factory = workflow.build_provider

    def watch(*args, **kwargs):
        provider = factory(*args, **kwargs)
        fixture.provider.append(provider)
        return provider

    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("no sockets"))
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", transport)
    monkeypatch.setattr(OpenAICompatibleProvider, "_wait_retry", lambda *args: fixture.waits.append(True))
    monkeypatch.setattr(workflow, "build_provider", watch)
    fixture.run = run
    fixture.setup = setup
    return fixture


@pytest.mark.parametrize("fail", [False, True])
def test_one_authorized_wire_or_503_no_retry(wire, fail, caplog):
    wire.fail = fail
    wire.side["budget"] = {"maximum_tokens": 9000, "max_tokens_per_request": 128, "maximum_cost": 0.05}
    wire.task["ai"]["budget"].update(maximum_requests=3, maximum_cost=0.09)
    result = wire.run()
    assert len(wire.sent) == 1 and wire.dns and not wire.waits
    body = json.loads(wire.sent[0])
    assert body["max_tokens"] == 128
    assert len(body["messages"]) == 1
    prompt = body["messages"][0]["content"]
    assert _RIGHT in prompt and _WRONG in prompt
    for marker in (
        "private_task",
        "training-id",
        "never-send-config",
        "synthetic_test_only",
        "2032",
        "2030",
        "accepted-local",
        "sealed-local",
        "samples.invalid",
        "https://",
        "operator_ref",
    ):
        assert marker not in prompt
    budget = wire.provider[0].budget
    assert budget.maximum_requests == budget.requests == budget.logical_requests == 1
    assert budget.maximum_cost == 0.05 and budget.maximum_tokens == len(wire.sent[0]) + 256 + 128
    if fail:
        assert not result["candidates"] and result["deadline_review"]["provider_counts"] is None
        assert "untrusted-error-body" not in caplog.text + json.dumps(result)
    else:
        assert result["candidates"][0]["comparison"]["improves_safely"]
        assert result["deadline_review"]["provider_counts"] == {
            "logical_requests": 1,
            "network_attempts": 1,
            "unknown_usage_attempts": 0,
            "unknown_cost_attempts": 0,
        }


@pytest.mark.parametrize("source", ["task", "workspace"])
@pytest.mark.parametrize(
    "budget",
    [
        {"maximum_tokens": 10},
        {"maximum_input_characters": 20},
        {"max_tokens_per_request": 12},
        {"maximum_cost": 0.0001},
        {"max_cost": 0.0001},
        {"maximum_cost": 0.0001, "max_cost": 0.99},
        {"max_cost": 0.0001, "maximum_cost": 0.99},
        {"max_cost": True},
        {"maximum_tokens": "99999"},
        {"currency": "EUR"},
        {"cost_permitted": True},
    ],
)
def test_all_budget_spellings_intersect_before_transport(wire, source, budget):
    target = wire.task["ai"] if source == "task" else wire.side
    target.setdefault("budget", {}).update(budget)
    with pytest.raises(ValueError):
        wire.run()
    assert not wire.dns and not wire.sent and not wire.waits


@pytest.mark.parametrize("source", ["task", "workspace"])
@pytest.mark.parametrize("flag", ["false", "true", 1, False, None])
def test_privacy_needs_literal_true_in_both_places(wire, source, flag):
    target = wire.task["ai"] if source == "task" else wire.side
    target["privacy"]["allow_page_text"] = flag
    with pytest.raises(ValueError):
        wire.run()
    assert not wire.dns and not wire.sent


@pytest.mark.parametrize(
    "key",
    [
        "input_per_million",
        "output_per_million",
        "currency",
        "cache_write_per_million",
        "cached_input_per_million",
        "pricing",
        "budget",
    ],
)
def test_no_unpriced_or_unbounded_mode(wire, key):
    ai = wire.task["ai"]
    provider = ai["providers"]["unit"]
    if key == "budget":
        del ai["budget"]
    elif key == "pricing":
        del provider["pricing"]
    else:
        del provider["pricing"][key]
    with pytest.raises(ValueError):
        wire.run()
    assert not wire.dns and not wire.sent


@pytest.mark.parametrize(
    "change",
    [
        "changed-terms",
        "refused",
        "repeated-key",
        "currency",
        "extra-price",
        "cache-write",
        "fallback",
        "other-model",
        "other-budget",
        "nested-budget",
        "infinite",
    ],
)
def test_never_silently_rebind_or_change_price_authority(wire, change):
    ai = wire.task["ai"]
    annotation = None
    if change in ("changed-terms", "refused", "repeated-key"):
        annotation = wire.setup()
        if change == "repeated-key":
            wire.side_path.write_bytes(b'{"privacy":{"allow_page_text":false,"allow_page_text":true}}')
        elif change == "refused":
            _write(wire.side_path, {"privacy": {"allow_page_text": False}})
        else:
            _write(wire.side_path, {**wire.side, "budget": {"max_cost": 0.11}})
    elif change == "fallback":
        ai["providers"]["other"] = wire.settings
        ai["fallback"] = ["other"]
    elif change == "nested-budget":
        ai["providers"]["unit"]["budget"] = {"maximum_tokens": 7}
    elif change == "other-budget":
        wire.side["providers"] = {"unit": {"budget": {"max_cost": 0.0001}}}
    elif change == "other-model":
        wire.side["default_provider"] = "unapproved"
    elif change == "extra-price":
        wire.side["pricing"] = {**wire.settings["pricing"], "flat_fee": 2}
    elif change == "cache-write":
        wire.side["pricing"] = {**wire.settings["pricing"], "cache_write_per_million": 1000000}
    elif change == "infinite":
        wire.side["budget"] = {"max_cost": float("inf")}
    else:
        wire.side["providers"] = {"unit": {"pricing": {**wire.settings["pricing"], "currency": "JPY"}}}
    with pytest.raises(ValueError):
        wire.run(annotation)
    assert not wire.dns and not wire.sent


@pytest.mark.parametrize("counts", [{}, {"total_tokens": 10}])
def test_usage_without_reliable_cost_will_not_confirm_candidate(wire, counts):
    wire.usage = counts
    result = wire.run()
    assert len(wire.sent) == 1 and not wire.waits and not result["candidates"]
    assert result["deadline_review"]["provider_counts"]["unknown_cost_attempts"] == 1
    assert "计量" in result["deadline_review"]["reason"]


@pytest.mark.parametrize(
    "workspace_rates",
    [
        {"output_per_million": 23},
        {"input_per_million": 10, "cache_write_per_million": 30, "cached_input_per_million": 5},
    ],
)
def test_guard_reservation_and_settlement_use_the_same_stricter_rates(wire, monkeypatch, workspace_rates):
    from omnicrawler.services.ai_accounting import AIRequestAccounting

    base = wire.task["ai"]["providers"]["unit"]["pricing"]
    wire.side["pricing"] = {**base, **workspace_rates}
    wire.side["providers"] = {"unit": {"pricing": {**base, "cached_input_per_million": 3}}}
    wire.usage["prompt_tokens_details"] = {"cached_tokens": 5, "cache_write_tokens": 7}
    expected = {**base, **workspace_rates}
    expected["cached_input_per_million"] = max(expected["cached_input_per_million"], 3)
    raw = wire.setup()
    originals = (wire.kw["config_path"].read_bytes(), wire.side_path.read_bytes())
    observed = []
    reserve, settle = AIRequestAccounting.reserve, AIRequestAccounting.settle

    def record_reservation(self, payload):
        key = reserve(self, payload)
        observed.append((dict(self.pricing), self.budget._reservations[key][1]))
        return key

    def record_settlement(self, key, value):
        result = settle(self, key, value)
        observed.append((dict(self.pricing), result["estimated_cost"]))
        return result

    monkeypatch.setattr(AIRequestAccounting, "reserve", record_reservation)
    monkeypatch.setattr(AIRequestAccounting, "settle", record_settlement)
    assert wire.run(raw)["candidates"][0]["comparison"]["improves_safely"]
    assert len(wire.sent) == 1 and [price for price, cost in observed] == [expected, expected]
    payload = json.loads(wire.sent[0])
    input_bound = len(json.dumps(payload["messages"], ensure_ascii=False).encode()) + 256
    max_in = max(
        expected[k] for k in ("input_per_million", "cached_input_per_million", "cache_write_per_million")
    )
    reserved = (input_bound * max_in + payload["max_tokens"] * expected["output_per_million"]) / 1_000_000
    settled = (
        (47 - 5 - 7) * expected["input_per_million"]
        + 5 * expected["cached_input_per_million"]
        + 7 * expected["cache_write_per_million"]
        + 21 * expected["output_per_million"]
    ) / 1_000_000
    assert observed[0][1] == pytest.approx(reserved)
    assert observed[1][1] == pytest.approx(settled)
    assert wire.provider[0].budget.cost == pytest.approx(settled)
    assert originals == (wire.kw["config_path"].read_bytes(), wire.side_path.read_bytes())


def _claims(wire):
    return list(wire.side_path.parent.glob(".deadline-consent-*.used"))


@pytest.mark.parametrize("case", ["ok", "503", "unknown", "transport", "preview-failed", "interrupted"])
def test_deadline_relaunch_cannot_reuse_approval(wire, monkeypatch, case):
    from pathlib import Path

    from omnicrawler.cli import main

    note = wire.setup()
    saved = note.read_bytes()
    args = ["repair", "preview", "-c", str(wire.kw["config_path"]), "--evidence", str(wire.kw["evidence"]),
            "--review-deadline", str(note)]
    main(args)
    assert not _claims(wire) and not wire.sent and not wire.dns

    with monkeypatch.context() as edit:
        http = urllib.request.OpenerDirector.open

        def attempt(*a, **kw):
            (marker,) = _claims(wire)
            assert marker.read_bytes() == b"deadline-claim-v1\n"
            if case in ("transport", "interrupted"):
                wire.sent.append(b"synthetic")
                if case == "interrupted":
                    raise KeyboardInterrupt
                raise OSError("simulated")
            return http(*a, **kw)

        def broken_write(*a, **kw):
            raise OSError("write-preview")

        edit.setattr(urllib.request.OpenerDirector, "open", attempt)
        wire.fail = case == "503"
        if case == "unknown":
            wire.usage = {}
        if case == "interrupted":
            with pytest.raises(KeyboardInterrupt):
                wire.run(note)
        elif case == "preview-failed":
            edit.setattr(workflow, "atomic_write", broken_write)
            with pytest.raises(OSError, match="write-preview"):
                wire.run(note)
        else:
            main([*args, "--generate"])
    assert len(wire.sent) == 1 and not wire.waits and note.read_bytes() == saved
    (marker,) = _claims(wire)
    before = (marker.read_bytes(), marker.stat().st_mtime_ns, len(wire.dns))
    with pytest.raises((ValueError, SystemExit)):
        main([*args, "--generate"])
    copy = Path(note).with_name("equivalent.json")
    copy.write_text(json.dumps(json.loads(saved), sort_keys=True, ensure_ascii=True, indent=3), encoding="utf8")
    assert copy.read_bytes() != saved
    with pytest.raises(ValueError, match="占用"):
        wire.run(copy)
    assert (marker.read_bytes(), marker.stat().st_mtime_ns, len(wire.dns)) == before
    assert len(wire.sent) == 1 and not wire.waits
    main(args)  # Local verification is not a request and cannot release a claim.
    assert _claims(wire) == [marker] and len(wire.sent) == 1


def test_only_separately_approved_statement_can_claim_again(wire):
    first = wire.setup()
    wire.run(first)
    # Synthetic declarations, not permission to generate another one on behalf of an operator.
    kw = {"confirmed_utc": "2020-03-07T01:02:04Z"}
    with pytest.raises(ValueError):
        wire.run(_annotation(wire.kw, **kw, approved_for_model=False))
    assert len(wire.sent) == len(_claims(wire)) == 1
    wire.run(_annotation(wire.kw, **kw, approved_for_model=True))
    assert len(wire.sent) == len(_claims(wire)) == 2


@pytest.mark.parametrize("failure", ["truncated", "sync", "partial-write", "directory", "hardlink"])
def test_unverifiable_claim_never_transports_or_overwrites(wire, monkeypatch, failure):
    import hashlib
    import os

    note = wire.setup()
    digest = hashlib.sha256(json.dumps(json.loads(note.read_bytes()), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    marker = wire.side_path.parent / f".deadline-consent-{digest}.used"
    saved = note.read_bytes()

    def stop(*args):
        raise OSError("simulated fault")

    with monkeypatch.context() as edit:
        if failure == "truncated":
            marker.write_bytes(b"")
        elif failure == "directory":
            marker.mkdir()
        elif failure == "hardlink":
            os.link(note, marker)
        elif failure == "sync":
            edit.setattr(os, "fsync", stop)
        else:
            edit.setattr(os, "write", lambda *args: 0)
        with pytest.raises(ValueError, match="占用"):
            wire.run(note)
    assert marker.exists() and saved == note.read_bytes()
    with pytest.raises(ValueError, match="占用"):
        wire.run(note)
    assert not wire.sent and not wire.dns


def test_same_name_replacement_workspace_does_not_inherit_permission(wire):
    note = wire.setup()
    work = wire.side_path.parent
    work.rename(work.with_name("old"))
    work.mkdir()
    _write(wire.side_path, wire.side)
    with pytest.raises(ValueError):
        wire.run(note)
    assert not wire.sent and not wire.dns and not _claims(wire)


def test_over_budget_does_not_consume_approval(wire):
    wire.task["ai"]["budget"]["max_cost"] = 0.000001
    with pytest.raises(ValueError, match="预算"):
        wire.run()
    assert not wire.sent and not wire.dns and not _claims(wire)


def test_concurrent_approved_previews_staggered_after_validation(wire, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from omnicrawler.services import deadline_review

    note = wire.setup()
    checked, resume = Event(), Event()
    check = deadline_review.review_deadline

    def pause(*args):
        result = check(*args)
        if not checked.is_set():
            checked.set()
            assert resume.wait(15)
        return result

    monkeypatch.setattr(deadline_review, "review_deadline", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(wire.run, note)
        try:
            assert checked.wait(15)
            assert wire.run(note)["candidates"]
        finally:
            resume.set()
        with pytest.raises(ValueError, match="占用"):
            pending.result(timeout=15)
    assert len(wire.sent) == len(_claims(wire)) == 1 and not wire.waits


@pytest.mark.parametrize("target", ["workspace", "marker"])
def test_reparse_metadata_fails_closed_before_provider_transport(wire, monkeypatch, target):
    import stat
    from pathlib import Path

    note = wire.setup()
    work = wire.side_path.parent
    lstat = Path.lstat

    def metadata(path):
        info = lstat(path)
        if (path == work if target == "workspace" else path.name.startswith(".deadline-consent-")):
            return SimpleNamespace(st_mode=info.st_mode, st_ino=info.st_ino, st_dev=info.st_dev,
                                   st_size=info.st_size, st_nlink=info.st_nlink,
                                   st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return info

    monkeypatch.setattr(Path, "lstat", metadata)
    with pytest.raises(ValueError):
        wire.run(note)
    assert not wire.sent and not wire.dns


def test_policy_change_during_claim_prevents_send_and_retains_marker(wire, monkeypatch):
    import os

    note = wire.setup()
    original = wire.side_path.read_bytes()
    sync = os.fsync

    def revoke(fd):
        sync(fd)
        _write(wire.side_path, {"privacy": {"allow_page_text": False}})

    with monkeypatch.context() as edit:
        edit.setattr(os, "fsync", revoke)
        with pytest.raises(ValueError, match="占用"):
            wire.run(note)
    assert len(_claims(wire)) == 1 and not wire.sent and not wire.dns
    wire.side_path.write_bytes(original)
    with pytest.raises(ValueError, match="占用"):
        wire.run(note)
    assert not wire.sent and not wire.dns
