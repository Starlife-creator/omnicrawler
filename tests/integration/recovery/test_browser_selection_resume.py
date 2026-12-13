"""Real CLI/SQLite recovery with only transport replaced. No browser or network."""
from __future__ import annotations

import json
import socket
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler import cli
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.pipeline import Pipeline
from omnicrawler.pipeline_ops.provenance import write_pdf_source_manifest
from omnicrawler.runtime.run_control import RunControl
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

_MARKER = "_browser_selection_v1"
_FIRST, _SECOND = ("http://127.0.0.1/one", "http://127.0.0.1/two")
_SELECT = {"action": "select_option", "selector": "#private-filter", "value": "private-blue"}
_CHANGED = {**_SELECT, "value": "private-red"}


class _Case:
    def __init__(self, root: Path, capsys):
        self.path = root / "task.yaml"
        self.workspace = root / "work"
        self.db = self.workspace / "state.sqlite3"
        self.capsys = capsys
        self.settings = {
            "project": {"name": "fixture", "workspace": "work"},
            "source": {"kind": "browser", "seeds": [_FIRST, _SECOND]},
            "browser": {"actions": [dict(_SELECT)]},
            "crawl": {"max_depth": 0, "max_pages": 4, "concurrency": 1},
            "http": {"allow_private_network": True, "resolve_dns": False, "respect_robots": False,
                     "delay_seconds": 0, "retries": 0, "auto_browser_fallback": False},
            "extract": {"mode": "html", "fields": {"title": {"selector": "h1", "required": True}}},
            "outputs": {"jsonl": True, "csv": False, "xlsx": False},
        }
        self.hits: list[tuple[str, str, dict]] = []
        self.fail: set[str] = set()
        self.html = b"<html><body><h1>offline</h1></body></html>"

    def fetch(self, request):
        self.hits.append((request.url, request.fingerprint, dict(request.meta)))
        if request.url in self.fail:
            raise RuntimeError("fixture failure")
        return FetchResult(request, request.url, 200, {"content-type": "text/html"}, self.html, 0)

    def save(self):
        self.path.write_text(json.dumps(self.settings), encoding="utf-8")

    def call(self, *args, code=0):
        self.save()
        actual: object = 0
        try:
            cli.main(["--json", *args, "-c", str(self.path)])
        except SystemExit as exc:
            actual = exc.code
        out, err = self.capsys.readouterr()
        data = json.loads(out)
        assert actual == code, (actual, data, err)
        assert not any(s in out + err for s in ("private-blue", "private-red", "#private-filter", _MARKER))
        return data

    def rows(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute("SELECT * FROM frontier ORDER BY id")]

    def snapshot(self, *, include_audits=False):
        with closing(sqlite3.connect(self.db)) as db:
            rows = [list(db.execute(f"SELECT * FROM {table} ORDER BY rowid")) for table in
                    ("runs", "run_state_events", "frontier", "records", "responses", "errors",
                     "stage_checkpoints", "export_commits")]
            if include_audits:
                rows.append(list(db.execute("SELECT * FROM audit_events ORDER BY rowid")))
        outputs = {p: p.read_bytes() for p in (self.workspace / "output").rglob("*") if p.is_file()}
        return rows, outputs, RunControl(self.workspace).path.read_bytes(), list(self.hits)

    def pending(self):
        start = len(self.hits)
        self.call("run", "--max-pages", "1")
        rows = self.rows()
        assert [(r["url"], r["status"]) for r in rows] == [(_FIRST, "done"), (_SECOND, "pending")]
        assert [hit[0] for hit in self.hits[start:]] == [_FIRST]
        assert rows[1]["fingerprint"] == CrawlRequest(_SECOND).fingerprint
        assert (self.workspace / "output" / "records.jsonl").read_bytes()
        return rows[1]

    def refused(self, *args, unknown=False):
        RunControl(self.workspace).request_stop()
        check_audits = args[:2] == ("recovery", "retry-discovery")
        before = self.snapshot(include_audits=check_audits)
        error = self.call(*args, code=1)["error"]
        assert error["is_retryable"] is False
        assert "select_option" in error["message"] and "新工作区" in error["message"]
        assert ("无法确认" if unknown else "不一致") in error["message"]
        assert self.snapshot(include_audits=check_audits) == before


@pytest.fixture
def case(tmp_path, monkeypatch, capsys):
    example = _Case(tmp_path, capsys)

    def offline(*_args, **_kwargs):
        pytest.fail("no network traffic in the injected fixture")

    monkeypatch.setattr(socket, "getaddrinfo", offline)
    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(Pipeline, "_thread_fetcher", lambda _pipeline, _name: example)
    return example


@pytest.mark.parametrize("mutation", [
    "value", "selector", "fallback", "role", "name", "optional", "if_present", "dropped", "added",
    "order", "position", "name-change", "id-change", "name-to-id", "id-to-name", "path", "driver",
])
def test_resume_checks_each_saved_render_request_before_any_new_run(case, mutation):
    project = case.settings["project"]
    actions = case.settings["browser"]["actions"]
    if mutation == "order":
        actions.append({"action": "select_option", "selector": "#other", "value": "en"})
    if mutation == "added":
        actions.clear()
    if mutation in {"id-change", "id-to-name"}:
        project["task_id"] = project["name"]
    if mutation == "name":
        actions[0].update(role="combobox", name="old")
    case.pending()
    if mutation in {"value", "selector", "role", "name", "optional", "if_present", "fallback"}:
        key = "selectors" if mutation == "fallback" else mutation
        actions[0][key] = {"selectors": [".fallback"], "optional": True, "if_present": True}.get(key, "private-red")
    elif mutation == "dropped":
        actions.clear()
    elif mutation == "added":
        actions.append(_SELECT)
    elif mutation == "order":
        actions.reverse()
    elif mutation == "position":
        actions.insert(0, {"action": "wait_ms", "value": "1"})
    elif mutation == "driver":
        case.settings["browser"]["engine"] = "selenium"
    elif mutation == "name-change":
        project["name"] = "different"
    elif mutation == "name-to-id":
        project["task_id"] = project["name"]
    elif mutation == "id-to-name":
        del project["task_id"]
    elif mutation == "id-change":
        project["task_id"] = "different"
    else:
        case.path = case.path.with_name("different.yaml")
    case.refused("resume")


@pytest.mark.parametrize("command", [("resume",), ("recovery", "continue")])
def test_interrupted_request_and_old_run_are_not_superseded(case, command):
    case.pending()
    with StateStore(case.db) as state:
        old = state.start_run("fixture", str(case.path))
        assert state.claim(1)[0].url == _SECOND
        state.transition_run(old, "paused")
    case.settings["browser"]["actions"] = [_CHANGED]
    case.refused(*command)


@pytest.mark.parametrize("command", [
    ("resume", "--retry-failed"), ("recovery", "retry-failed"),
    ("recovery", "retry-failed", "--limit", "1"), ("recovery", "retry-failed", "--fingerprint"),
])
def test_explicit_failure_replay_checks_the_original_selection(case, command):
    case.fail.add(_SECOND)
    case.call("run")
    failed = case.rows()[1]
    assert (failed["status"], failed["attempts"], failed["last_error"]) == ("failed", 1, "fixture failure")
    case.settings["browser"]["actions"] = [_CHANGED]
    case.fail.clear()
    if command[-1] == "--fingerprint":
        command += (failed["fingerprint"],)
    case.refused(*command)
    # A plain resume does not replay dead letters.
    case.call("resume")
    assert case.rows()[1] == failed
    assert len(case.hits) == 2
    case.settings["browser"]["actions"] = [_SELECT]
    case.call("resume", "--retry-failed")
    assert case.rows()[1]["status"] == "done"
    assert [h[0] for h in case.hits] == [_FIRST, _SECOND, _SECOND]


def test_service_retry_without_resume_checks_before_reseeding(case):
    case.fail.add(_SECOND)
    case.call("run")
    case.settings["browser"]["actions"] = [_CHANGED]
    case.save()
    before = case.snapshot()
    with pytest.raises(ValueError, match="select_option"):
        ApplicationService(case.path).run(retry_failed=True)
    assert case.snapshot() == before


@pytest.mark.parametrize("legacy", [True, False])
def test_unproven_selection_is_not_a_proven_change(case, legacy):
    case.pending()
    with closing(sqlite3.connect(case.db)) as db, db:
        transform = "json_remove(meta_json, ?)" if legacy else "json_set(meta_json, ?, 'bad')"
        db.execute(f"UPDATE frontier SET meta_json={transform} WHERE status='pending'", ("$." + _MARKER,))
    case.refused("resume", unknown=True)


@pytest.mark.parametrize("kind", ["browser", "static_html"])
def test_legacy_without_selection_and_non_rendered_inputs_keep_their_old_behavior(case, kind):
    case.settings["source"]["kind"] = kind
    case.settings["browser"]["actions"] = []
    saved = case.pending()
    with closing(sqlite3.connect(case.db)) as db, db:
        db.execute("UPDATE frontier SET meta_json=json_remove(meta_json, ?)", ("$." + _MARKER,))
    if kind == "static_html":
        case.settings["browser"]["actions"] = [_SELECT]
        assert not saved["render"]
    case.call("resume")
    assert [h[0] for h in case.hits] == [_FIRST, _SECOND]
    assert case.rows()[1]["status"] == "done"


def test_same_effective_selection_preserves_fingerprints_and_does_not_expose_the_binding(case):
    case.settings["project"]["task_id"] = "stable"
    case.settings["browser"]["actions"][0]["value"] = 42
    saved = case.pending()
    assert "#private-filter" not in saved["meta_json"]
    assert _MARKER in json.loads(saved["meta_json"])
    case.settings["browser"]["actions"][0].update(value="42", optional=False, if_present=False)
    case.settings["browser"]["provider_id"] = "playwright"
    case.settings["project"]["name"] = "renamed"
    case.settings["crawl"]["max_pages"] = 9
    case.call("resume")
    assert case.hits[-1][:2] == (_SECOND, saved["fingerprint"])
    assert all(_MARKER not in hit[2] for hit in case.hits)
    assert [r["status"] for r in case.rows()] == ["done", "done"]


def test_fresh_explicit_seed_is_bound_to_the_new_selection_only(case):
    old = case.pending()
    case.settings["browser"]["actions"] = [_CHANGED]
    current = case.pending()
    assert old["fingerprint"] == current["fingerprint"]
    case.settings["browser"]["actions"] = [_SELECT]
    case.refused("resume")
    case.settings["browser"]["actions"] = [_CHANGED]
    case.call("resume")
    assert case.hits[-1][0] == _SECOND
    assert case.rows()[1]["status"] == "done"


def test_discovered_page_and_rediscovery_keep_the_owning_selection(case):
    case.settings["source"]["seeds"] = [_FIRST]
    case.html = b'<h1>offline</h1><a href="/two">next</a>'
    case.call("run")
    parent, = case.rows()
    assert parent["status"] == "done"
    case.settings["crawl"]["max_depth"] = 1
    assert case.call("recovery", "retry-discovery", "--fingerprint", parent["fingerprint"])["queued"] == 1
    case.call("resume", "--max-pages", "1")
    _, child = case.rows()
    assert (child["status"], child["render"], child["parent_url"]) == ("pending", 1, _FIRST)
    case.settings["browser"]["actions"] = [_CHANGED]
    case.refused("resume")
    case.settings["browser"]["actions"] = [_SELECT]
    case.call("resume")
    assert [hit[0] for hit in case.hits] == [_FIRST, _FIRST, _SECOND]
    assert all(_MARKER not in hit[2] for hit in case.hits)


@pytest.mark.parametrize("selection", ["fingerprint", "limit"])
def test_retry_filters_before_comparison_and_never_partly_changes_a_batch(case, selection):
    case.fail.add(_SECOND)
    case.call("run")
    mismatch = case.rows()[1]
    # Simulate a mixed queue with an older, ordinary failure eligible first.
    plain = CrawlRequest("http://127.0.0.1/plain")
    with StateStore(case.db) as state:
        state.enqueue(plain)
        state.mark_failed(plain, OSError("unrelated failure"), max_attempts=1)
        with state.conn:
            state.conn.execute("UPDATE frontier SET updated_at='2000' WHERE fingerprint=?", (plain.fingerprint,))
    case.settings["browser"]["actions"] = [_CHANGED]
    args = ("recovery", "retry-failed")
    case.refused(*args)
    chosen = ("--fingerprint", plain.fingerprint) if selection == "fingerprint" else ("--limit", "1")
    assert case.call(*args, *chosen)["retried"] == 1
    assert case.rows()[1] == mismatch
    assert case.rows()[2]["status"] == "pending"


def test_known_selection_is_not_inferred_from_the_latest_run(case):
    case.pending()
    case.settings["browser"]["actions"] = [_CHANGED]
    case.settings["source"]["seeds"] = [_FIRST]
    case.call("run", "--max-pages", "1")
    assert case.rows()[1]["status"] == "pending"
    case.refused("resume")
    case.settings["browser"]["actions"] = [_SELECT]
    case.call("resume")
    assert case.rows()[1]["status"] == "done"


def test_explicit_retry_that_revisits_completed_rows_checks_them_too(case):
    case.call("run")
    case.settings.update(updates={"enabled": True, "revisit_completed": True})
    case.settings["browser"]["actions"] = [_CHANGED]
    case.save()
    before = case.snapshot()
    with pytest.raises(ValueError, match="select_option"):
        ApplicationService(case.path).run(retry_failed=True)
    assert case.snapshot() == before


def test_same_selection_does_not_turn_a_failing_run_into_success(case):
    case.pending()
    case.fail.add(_SECOND)
    case.call("resume", code=1)
    failed = case.rows()[1]
    assert (failed["status"], failed["attempts"], failed["last_error"]) == ("failed", 1, "fixture failure")
    case.call("resume", "--retry-failed", code=1)
    assert [hit[0] for hit in case.hits] == [_FIRST, _SECOND, _SECOND]
    assert case.rows()[1]["attempts"] == 1


def test_pdf_source_manifest_keeps_public_metadata_but_not_the_queue_binding(case):
    saved = case.pending()
    with StateStore(case.db) as state:
        run = state.latest_run()["run_id"]
        path = case.workspace / "fixture.pdf"
        path.write_bytes(b"synthetic offline PDF receipt")
        request = CrawlRequest(_SECOND, render=True)
        result = FetchResult(request, _SECOND, 200, {"content-type": "application/pdf"}, path.read_bytes(), 0)
        state.save_artifact(run, result, path)
        manifest = write_pdf_source_manifest(case.workspace, state, run_id=run)
    entry = json.loads(Path(manifest["path"]).read_bytes())
    meta = json.loads(saved["meta_json"])
    saved_digest = meta.pop(_MARKER)
    assert entry["request_meta"] == meta and meta["root_url"] == _SECOND
    assert saved_digest not in json.dumps(entry)


def test_explicit_failure_filter_still_excludes_login_recovery(case):
    case.fail.add(_SECOND)
    case.call("run")
    with closing(sqlite3.connect(case.db)) as db, db:
        db.execute("UPDATE frontier SET meta_json=json_set(meta_json, '$._auth_failure.code', "
                   "'session_expired') WHERE status='failed'")
    old = case.rows()[1]
    case.settings["browser"]["actions"] = [_CHANGED]
    reply = case.call("recovery", "retry-failed", "--fingerprint", old["fingerprint"])
    assert reply["retried"] == 0 and case.rows()[1] == old


@pytest.mark.parametrize("mode", ["serial", "same-batch", "dfs", "removed", "unknown"])
def test_fresh_never_submits_an_unissued_row_under_different_options(case, monkeypatch, mode):
    from concurrent.futures import ThreadPoolExecutor

    from omnicrawler.sources.sources import GenericSource

    third = "http://127.0.0.1/three"
    case.settings["source"]["seeds"] = [_FIRST, _SECOND, third]
    case.call("run", "--max-pages", "1")
    if mode == "unknown":
        with closing(sqlite3.connect(case.db)) as db, db:
            db.execute("UPDATE frontier SET meta_json=json_remove(meta_json, ?) WHERE url=?",
                       ("$." + _MARKER, third))
    prior = case.rows()[2]
    previous_export = (case.workspace / "output" / "records.jsonl").read_bytes()
    seen = []
    submitted = []
    seed = GenericSource.seed
    submit = ThreadPoolExecutor.submit

    def observed_submit(pool, fn, *args, **kwargs):
        if getattr(fn, "__func__", None) is Pipeline._fetch_checked:
            submitted.append(args[-1].url)
        return submit(pool, fn, *args, **kwargs)

    def once(source):
        seen.append(source.kind)
        return seed(source)

    monkeypatch.setattr(GenericSource, "seed", once)
    monkeypatch.setattr(ThreadPoolExecutor, "submit", observed_submit)
    case.settings["source"]["seeds"] = [_FIRST, _SECOND]
    case.settings["browser"]["actions"] = [] if mode == "removed" else [_CHANGED]
    if mode == "same-batch":
        case.settings["resources"] = {"profile": "performance", "adaptive_concurrency": False}
        case.settings["crawl"].update(concurrency=3, per_domain_concurrency=3)
    if mode == "dfs":
        case.settings["crawl"]["strategy"] = "dfs"
    error = case.call("run", "--max-pages", "3", code=1)["error"]
    assert seen == ["browser"]
    assert error["is_retryable"] is False and "select_option" in error["message"]
    assert ("无法确认" if mode == "unknown" else "不一致") in error["message"]
    # Earlier valid batches can finish; a rejected batch may not dispatch even a good sibling.
    first_batch_rejected = mode in {"same-batch", "dfs"}
    assert submitted == ([] if first_batch_rejected else [_FIRST, _SECOND])
    assert [h[0] for h in case.hits] == [_FIRST, *submitted]
    assert case.rows()[2] == prior and prior["status"] == "pending"
    assert [r["status"] for r in case.rows()[:2]] == ["pending" if first_batch_rejected else "done"] * 2
    assert (case.workspace / "output" / "records.jsonl").read_bytes() == previous_export
    with StateStore(case.db) as state:
        assert state.latest_run()["status"] == "failed"
    if mode == "serial":
        case.settings["browser"]["actions"] = [_SELECT]
        case.call("resume")
        assert seen == ["browser"] and case.hits[-1][0] == third


@pytest.mark.parametrize("collision", ["render", "child"])
def test_fresh_force_collision_cannot_launder_stale_render_metadata(case, collision):
    case.pending()
    if collision == "child":
        with closing(sqlite3.connect(case.db)) as db, db:
            db.execute("UPDATE frontier SET depth=1, parent_url=? WHERE url=?", (_FIRST, _SECOND))
    old = case.rows()[1]
    case.settings["browser"]["actions"] = [_CHANGED]
    case.settings["source"]["seeds"] = [_SECOND]
    if collision == "render":
        case.settings["source"]["kind"] = "static_html"
    error = case.call("run", code=1)["error"]
    assert "select_option" in error["message"]
    assert [h[0] for h in case.hits] == [_FIRST]
    assert case.rows()[1]["meta_json"] == old["meta_json"] and case.rows()[1]["status"] == "pending"


@pytest.mark.parametrize("change", ["reissued", "limited", "unchanged"])
def test_fresh_only_checks_the_actual_claim_winners(case, change):
    original = case.pending()
    if change != "unchanged":
        case.settings["browser"]["actions"] = [_CHANGED]
    if change != "reissued":
        case.settings["source"]["seeds"] = [_FIRST]
    case.call("run", "--max-pages", "1" if change == "limited" else "2")
    limited = change == "limited"
    assert [h[0] for h in case.hits] == ([_FIRST, _FIRST] if limited else [_FIRST, _FIRST, _SECOND])
    if limited:
        assert case.rows()[1] == original
    else:
        assert all(r["status"] == "done" for r in case.rows())
        assert all(_MARKER not in hit[2] for hit in case.hits)


def test_fresh_revisit_does_not_reinterpret_old_completed_work(case):
    case.call("run")
    old = case.rows()[1]
    case.settings.update(updates={"enabled": True, "revisit_completed": True})
    case.settings["source"]["seeds"] = [_FIRST]
    case.settings["browser"]["actions"] = [_CHANGED]
    error = case.call("run", code=1)["error"]
    assert "select_option" in error["message"]
    assert [h[0] for h in case.hits] == [_FIRST, _SECOND, _FIRST]
    assert old["status"] == "done" and case.rows()[1]["status"] == "pending"
    assert old["meta_json"] == case.rows()[1]["meta_json"]


@pytest.mark.parametrize("action", ["continue", "retry-failed"])
@pytest.mark.parametrize("evidence", ["changed", "missing", "invalid", "same"])
def test_recovery_preview_only_recommends_a_provable_selection(case, action, evidence):
    if action == "retry-failed":
        case.fail.add(_SECOND)
        case.call("run")
    else:
        case.pending()
    if evidence == "changed":
        case.settings["browser"]["actions"] = [_CHANGED]
    elif evidence != "same":
        with closing(sqlite3.connect(case.db)) as db, db:
            expr = "json_remove(meta_json, ?)" if evidence == "missing" else "json_set(meta_json, ?, 'bad')"
            db.execute(f"UPDATE frontier SET meta_json={expr} WHERE url=?", ("$." + _MARKER, _SECOND))
    before = case.snapshot()
    report = case.call("recovery", "overview")
    preview = report["action_previews"][action]
    permitted = evidence == "same"
    assert preview["available"] is permitted
    assert (report["recommended_action"] == action) is permitted
    unknown = evidence in {"missing", "invalid"}
    if not permitted:
        assert "select_option" in preview["effect"]
        assert ("无法确认" if unknown else "不一致") in preview["effect"]
    if action == "retry-failed":
        failure, = case.call("recovery", "failures")["failures"]
        assert failure["next_action"] == ("review_then_select_retry" if permitted else "review_browser_selection")
    assert case.snapshot() == before
    if permitted:
        # A prior positive preview is never an authorization for later recovery.
        case.settings["browser"]["actions"] = [_CHANGED]
    case.refused("recovery", action, unknown=unknown)


def test_read_only_sample_does_not_admit_selection_or_consume_formal_queue(case):
    case.pending()
    before = case.snapshot()
    error = case.call("sample", "--pages", "1", code=1)["error"]
    assert "只读" in error["message"]
    assert case.snapshot() == before


def test_mixed_failure_preview_restricts_only_the_stale_selection(case):
    third, fourth = "http://127.0.0.1/three", "http://127.0.0.1/four"
    case.settings["source"]["seeds"] = [_FIRST, _SECOND, third, fourth]
    case.fail.update([_SECOND, third, fourth])
    case.call("run")
    case.settings["source"]["seeds"] = [_SECOND]
    case.settings["browser"]["actions"] = [_CHANGED]
    case.call("run", code=1)
    with closing(sqlite3.connect(case.db)) as db, db:
        db.execute("UPDATE frontier SET meta_json=json_set(meta_json, '$._auth_failure.code', 'session_expired') "
                   "WHERE url=?", (fourth,))
    before = case.snapshot()
    report = case.call("recovery", "overview")
    assert not report["action_previews"]["retry-failed"]["available"]
    current, stale, expired = case.call("recovery", "failures")["failures"]
    assert [item["next_action"] for item in (current, stale, expired)] == [
        "review_then_select_retry", "review_browser_selection", "verified_login_recovery",
    ]
    assert "不一致" in stale["selection_issue"]
    assert all("selection_issue" not in item for item in (current, expired))
    assert case.snapshot() == before
    case.refused("recovery", "retry-failed", "--fingerprint", stale["fingerprint"])
    queued = case.call("recovery", "retry-failed", "--fingerprint", current["fingerprint"])
    assert queued["retried"] == 1
    assert [row["status"] for row in case.rows()] == ["done", "pending", "failed", "failed"]


def _discovery_gap(case):
    case.html = b'<h1>offline</h1><a href="/unvisited">next</a>'
    case.call("run")
    report = case.call("recovery", "coverage")
    assert {item["parent_fingerprint"] for item in report["gap_paths"]} == {
        row["fingerprint"] for row in case.rows()
    }
    return report["run_id"]


def _discovery_audits(case):
    with closing(sqlite3.connect(case.db)) as db:
        return db.execute("SELECT run_id,details_json FROM audit_events WHERE action='retry_discovery'").fetchall()


@pytest.mark.parametrize("change", [
    "different", "removed", "missing-row", "invalid-row", "missing-run", "invalid-run", "lost-inventory",
])
def test_retry_discovery_refuses_an_unproven_or_changed_render_parent_before_writes(case, change):
    case.settings["source"]["seeds"] = [_FIRST]
    run = _discovery_gap(case)
    case.settings["crawl"]["max_depth"] = 1
    if change in {"different", "removed"}:
        case.settings["browser"]["actions"] = [] if change == "removed" else [_CHANGED]
    elif change == "lost-inventory":
        with closing(sqlite3.connect(case.db)) as db, db:
            assert db.execute("DELETE FROM stage_checkpoints WHERE stage='discovery_inventory'").rowcount == 1
    else:
        if change.endswith("-row"):
            table, field, predicate = "frontier", "meta_json", "render=1"
        else:
            table, field, predicate = "stage_checkpoints", "payload_json", "stage='discovery_inventory'"
        expr = f"json_remove({field}, ?)" if change.startswith("missing") else f"json_set({field}, ?, 'bad')"
        with closing(sqlite3.connect(case.db)) as db, db:
            assert db.execute(f"UPDATE {table} SET {field}={expr} WHERE {predicate}", ("$." + _MARKER,)).rowcount == 1
    parent, = case.rows()
    case.refused("recovery", "retry-discovery", "--run-id", run, "--fingerprint", parent["fingerprint"],
                 unknown=change not in {"different", "removed"})
    assert _discovery_audits(case) == []


@pytest.mark.parametrize("transition", ["change", "remove", "add"])
def test_historical_discovery_cannot_borrow_a_later_fresh_binding(case, transition):
    case.settings["source"]["seeds"] = [_FIRST]
    if transition == "add":
        case.settings["browser"]["actions"] = []
    old = _discovery_gap(case)
    earlier, = case.rows()
    case.settings["browser"]["actions"] = [] if transition == "remove" else [_CHANGED]
    current = _discovery_gap(case)
    latest, = case.rows()
    assert old != current and earlier["fingerprint"] == latest["fingerprint"]
    assert json.loads(earlier["meta_json"])[_MARKER] != json.loads(latest["meta_json"])[_MARKER]
    case.settings["crawl"]["max_depth"] = 1
    args = ("recovery", "retry-discovery", "--fingerprint", latest["fingerprint"], "--run-id")
    case.refused(*args, old)
    assert _discovery_audits(case) == []
    assert case.call(*args, current)["queued"] == 1
    assert [r[0] for r in _discovery_audits(case)] == [current]


def test_discovery_rechecks_only_selected_parents_and_preserves_good_metadata(case):
    run = _discovery_gap(case)
    first, second = case.rows()
    case.settings["browser"]["actions"] = [_CHANGED]
    case.settings["source"]["seeds"] = [_SECOND]
    case.call("run")
    other = case.rows()[1]
    case.settings["browser"]["actions"] = [_SELECT]
    case.settings["crawl"]["max_depth"] = 1
    args = ("recovery", "retry-discovery", "--run-id", run, "--fingerprint", first["fingerprint"])
    case.refused(*args, "--fingerprint", second["fingerprint"])
    assert _discovery_audits(case) == []
    assert case.call(*args)["queued"] == 1
    queued, untouched = case.rows()
    assert untouched == other and queued["status"] == "pending"
    assert json.loads(queued["meta_json"]) == {**json.loads(first["meta_json"]), "rediscover": True}
    proof = json.loads(first["meta_json"])[_MARKER]
    assert proof not in json.dumps(case.call("recovery", "coverage", "--run-id", run))
    assert proof not in json.dumps(_discovery_audits(case))
    case.settings["browser"]["actions"] = [_CHANGED]
    case.refused("resume")


@pytest.mark.parametrize("kind", ["browser", "crawl"])
@pytest.mark.parametrize("inventory", [True, False])
def test_unmarked_no_selection_or_unrendered_discovery_keeps_legacy_behavior(case, kind, inventory):
    case.settings["source"].update(kind=kind, seeds=[_FIRST])
    case.settings["browser"]["actions"] = []
    run = _discovery_gap(case)
    with closing(sqlite3.connect(case.db)) as db, db:
        db.execute("UPDATE frontier SET meta_json=json_remove(meta_json, ?)", ("$." + _MARKER,))
        if inventory:
            db.execute("UPDATE stage_checkpoints SET payload_json=json_remove(payload_json, ?) "
                       "WHERE stage='discovery_inventory'", ("$." + _MARKER,))
        else:
            db.execute("DELETE FROM stage_checkpoints WHERE stage='discovery_inventory'")
    parent, = case.rows()
    if kind == "crawl":
        case.settings["browser"]["actions"] = [_CHANGED]
    case.settings["crawl"]["max_depth"] = 1
    assert case.call("recovery", "retry-discovery", "--run-id", run,
                     "--fingerprint", parent["fingerprint"])["queued"] == 1
    assert json.loads(case.rows()[0]["meta_json"]) == {**json.loads(parent["meta_json"]), "rediscover": True}


@pytest.mark.parametrize("from_browser", [True, False])
def test_discovery_identity_includes_historical_render_semantics(case, from_browser):
    case.settings["source"].update(kind="browser" if from_browser else "crawl", seeds=[_FIRST])
    old = _discovery_gap(case)
    before, = case.rows()
    # Model a rebuilt queue with a matching HTTP identity but different rendering.
    with closing(sqlite3.connect(case.db)) as db, db:
        db.execute("DELETE FROM frontier WHERE fingerprint=?", (before["fingerprint"],))
    case.settings["source"]["kind"] = "crawl" if from_browser else "browser"
    new = _discovery_gap(case)
    after, = case.rows()
    assert before["fingerprint"] == after["fingerprint"] and before["render"] != after["render"]
    case.settings["crawl"]["max_depth"] = 1
    args = ("recovery", "retry-discovery", "--fingerprint", after["fingerprint"], "--run-id")
    case.refused(*args, old, unknown=not from_browser)
    assert _discovery_audits(case) == []
    assert case.call(*args, new)["queued"] == 1


def test_second_inventory_write_cannot_replace_the_original_parent_binding(case):
    case.settings["source"]["seeds"] = [_FIRST]
    old = _discovery_gap(case)
    case.settings["browser"]["actions"] = [_CHANGED]
    case.call("run")
    parent, = case.rows()
    with StateStore(case.db) as state:
        # A late write can refresh the count, but not bless a historical parent under a later task.
        state.prepare_cycle(browser_selection=json.loads(parent["meta_json"])[_MARKER])
        state.save_discovery_edges(old, parent["fingerprint"], [])
        saved = state.checkpoint(old, "discovery_inventory", parent["fingerprint"])
        assert saved["payload"]["observed_edges"] == 0
    case.settings["crawl"]["max_depth"] = 1
    case.refused("recovery", "retry-discovery", "--run-id", old, "--fingerprint", parent["fingerprint"])
    assert _discovery_audits(case) == []


@pytest.mark.parametrize("damage", ["failed", "removed", "negative", "missing-count", "boolean", "invalid-json"])
def test_retry_discovery_cannot_use_an_invalid_inventory_as_a_legacy_receipt(case, damage):
    case.settings["source"]["seeds"] = [_FIRST]
    old = _discovery_gap(case)
    if damage == "removed":
        # A later fresh cycle removed the option: ignoring a failed old receipt looks like legacy.
        case.settings["browser"]["actions"] = []
        _discovery_gap(case)
    with closing(sqlite3.connect(case.db)) as db, db:
        invalid = {
            "failed": "status='failed'",
            "removed": "status='failed'",
            "negative": "payload_json=json_set(payload_json, '$.observed_edges', -1)",
            "missing-count": "payload_json=json_remove(payload_json, '$.observed_edges')",
            "boolean": "payload_json=json_set(payload_json, '$.observed_edges', json('false'))",
            "invalid-json": "payload_json='{'",
        }[damage]
        assert db.execute(f"UPDATE stage_checkpoints SET {invalid} WHERE stage='discovery_inventory' "
                          "AND run_id=?", (old,)).rowcount == 1
    case.settings["crawl"]["max_depth"] = 1
    parent, = case.rows()
    assert case.call("recovery", "coverage", "--run-id", old)["unrecorded_discovery_steps"] == 1
    case.refused("recovery", "retry-discovery", "--run-id", old,
                 "--fingerprint", parent["fingerprint"], unknown=True)
    assert _discovery_audits(case) == []


@pytest.mark.parametrize("lost", ["inventory", "marker"])
def test_retry_discovery_new_no_option_row_does_not_vouch_for_lost_older_evidence(case, lost):
    case.settings["source"]["seeds"] = [_FIRST]
    old = _discovery_gap(case)
    case.settings["browser"]["actions"] = []
    latest = _discovery_gap(case)
    parent, = case.rows()
    assert json.loads(parent["meta_json"])[_MARKER] == "none"
    with closing(sqlite3.connect(case.db)) as db, db:
        if lost == "inventory":
            change = db.execute("DELETE FROM stage_checkpoints WHERE stage='discovery_inventory' AND run_id=?", (old,))
        else:
            change = db.execute("UPDATE stage_checkpoints SET payload_json=json_remove(payload_json, ?) "
                                "WHERE stage='discovery_inventory' AND run_id=?", ("$." + _MARKER, old))
        assert change.rowcount == 1
    case.settings["crawl"]["max_depth"] = 1
    args = ("recovery", "retry-discovery", "--fingerprint", parent["fingerprint"], "--run-id")
    case.refused(*args, old, unknown=True)
    assert _discovery_audits(case) == []
    assert case.call(*args, latest)["queued"] == 1


def test_retry_discovery_legacy_parent_resumed_without_selection_can_still_be_revisited(case):
    case.settings["browser"]["actions"] = []
    case.html = b'<h1>offline</h1><a href="/unvisited">next</a>'
    parent = case.pending()["fingerprint"]
    with closing(sqlite3.connect(case.db)) as db, db:
        assert db.execute("UPDATE frontier SET meta_json=json_remove(meta_json, ?) WHERE fingerprint=?",
                          ("$." + _MARKER, parent)).rowcount == 1
    case.call("resume")
    active = case.call("recovery", "coverage")["run_id"]
    assert _MARKER not in json.loads(case.rows()[1]["meta_json"])
    case.settings["crawl"]["max_depth"] = 1
    assert case.call("recovery", "retry-discovery", "--run-id", active, "--fingerprint", parent)["queued"] == 1
