from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.runtime.recovery import RecoveryCenter
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore


class Site(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.server.hits.append((self.path, self.headers.get('If-None-Match')))  # type: ignore[attr-defined]
        if self.headers.get('If-None-Match'):
            self.send_response(304)
            self.end_headers()
            return
        links = '<a href="/a">A</a><a href="/a">A</a><a href="/b">B</a><a href="/denied">D</a><a href="/logout">L</a>'
        body = ('<html><body><h1>Page</h1>' + (links if self.path == '/' else '') + '</body></html>').encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('ETag', '"unchanged"')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):  # noqa: N802
        pass


@pytest.fixture
def site():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Site)
    server.hits = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def task(tmp_path: Path, site, *, depth: int = 0, pages: int = 100, follow: str = '') -> Path:
    raw = {
        'project': {'name': 'discovery-coverage', 'workspace': str(tmp_path / 'work')},
        'source': {'kind': 'crawl', 'seeds': [f'http://127.0.0.1:{site.server_port}/'], 'follow_xpath': follow},
        'crawl': {'max_depth': depth, 'max_pages': pages, 'deny_patterns': ['/denied$'], 'concurrency': 2},
        'http': {'allow_private_network': True, 'resolve_dns': False, 'respect_robots': False,
                 'delay_seconds': 0, 'retries': 0},
        'extract': {'mode': 'html', 'fields': {'title': {'selector': 'h1', 'required': True}}},
        'updates': {'enabled': True},
    }
    path = tmp_path / 'task.yaml'
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    return path


def test_depth_boundary_lists_missing_links_and_safe_revisit_completes_them(site, tmp_path):
    path = task(tmp_path, site)
    initial = ApplicationService(path).run()
    center = RecoveryCenter(load_config(path))
    report = center.coverage(limit=2)
    assert initial['coverage']['observed_traversal'] == 'partial'
    assert report['site_coverage'] == 'unknown'
    assert report['known_discovery_gaps'] == 4
    assert report['gap_paths_total'] == 4  # repeated /a is one path, not two missing pages
    assert report['truncated'] and report['next_offset'] == 2
    rest = center.coverage(limit=2, offset=2)
    paths = report['gap_paths'] + rest['gap_paths']
    assert {row['decision'] for row in paths} == {'depth_limit', 'scope_rejected'}
    assert len({row['fingerprint'] for row in paths}) == 4
    parent = paths[0]['parent_fingerprint']
    with pytest.raises(ValueError, match='max_depth'):
        center.retry_discovery([parent])

    raw = yaml.safe_load(path.read_text())
    raw['crawl']['max_depth'] = 2
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    center = RecoveryCenter(load_config(path))
    assert center.retry_discovery([parent], run_id=initial['run_id'])['queued'] == 1
    before = list(site.hits)
    resumed = ApplicationService(path).run(resume=True)
    assert resumed['status'] == 'succeeded'
    assert ('/', None) in site.hits[len(before):], 'revisit must request a body even with an existing ETag'
    assert {url for url, _ in site.hits} == {'/', '/a', '/b'}
    current = center.coverage()
    assert current['known_discovery_gaps'] == 2  # real deny/write guards stay blocked
    historical = center.coverage(run_id=initial['run_id'])
    assert historical["known_discovery_gaps"] == 2
    assert historical["coverage_at_run_end"]["known_discovery_gaps"] == 4
    assert historical["coverage_at_run_end"]["site_coverage"] == "unknown"
    assert {row['decision'] for row in historical['gap_paths']} == {'scope_rejected'}
    with StateStore(center.database) as state:
        row = state.conn.execute('SELECT meta_json FROM frontier WHERE fingerprint=?', (parent,)).fetchone()
        assert 'rediscover' not in json.loads(row[0]), 'one revisit must not disable conditional requests forever'
        assert state.conn.execute("SELECT COUNT(*) FROM audit_events WHERE action='retry_discovery'").fetchone()[0] == 1


def test_page_budget_reports_unfinished_work_and_resume_keeps_prior_gaps_visible(site, tmp_path):
    path = task(tmp_path, site, depth=2, pages=1)
    first = ApplicationService(path).run()
    assert first['coverage']['workspace_frontier']['pending'] == 2
    assert first['coverage']['observed_traversal'] == 'partial'
    resumed = ApplicationService(path).run(resume=True, max_pages=10)
    assert resumed['coverage']['workspace_unfinished_requests'] == 0
    assert resumed['coverage']['historical_gap_paths'] == 2
    historical = RecoveryCenter(load_config(path)).coverage(run_id=first["run_id"])
    assert historical["workspace_unfinished_requests"] == 0
    assert historical["coverage_at_run_end"]["workspace_unfinished_requests"] == 2
    assert resumed['coverage']['observed_traversal'] == 'partial'


def test_follow_filter_is_visible_and_can_be_reconsidered_after_config_change(site, tmp_path):
    path = task(tmp_path, site, depth=2, follow='//a[@href="/a"]')
    first = ApplicationService(path).run()
    center = RecoveryCenter(load_config(path))
    report = center.coverage()
    assert {row['url'].rsplit('/', 1)[-1] for row in report['gap_paths']} == {'b', 'denied', 'logout'}
    assert all(row['decision'] == 'follow_filter' for row in report['gap_paths'])
    parent = report['gap_paths'][0]['parent_fingerprint']
    raw = yaml.safe_load(path.read_text())
    raw['source']['follow_xpath'] = ''
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    RecoveryCenter(load_config(path)).retry_discovery([parent], run_id=first['run_id'])
    ApplicationService(path).run(resume=True)
    assert '/b' in {url for url, _ in site.hits}
    assert '/denied' not in {url for url, _ in site.hits}
    assert '/logout' not in {url for url, _ in site.hits}


def test_revisit_preflight_is_atomic_and_rechecks_current_scope(site, tmp_path):
    path = task(tmp_path, site)
    ApplicationService(path).run()
    center = RecoveryCenter(load_config(path))
    parent = center.coverage()['gap_paths'][0]['parent_fingerprint']
    center.config.raw['crawl']['max_depth'] = 2
    with pytest.raises(ValueError, match='no recorded'):
        center.retry_discovery([parent, 'not-a-parent'])
    with StateStore(center.database) as state:
        assert state.pending_count() == 0
    center.config.raw['crawl']['deny_patterns'] = ['/$']
    with pytest.raises(ValueError, match='outside current scope'):
        center.retry_discovery([parent])
    with StateStore(center.database) as state:
        assert state.pending_count() == 0
        assert state.conn.execute("SELECT COUNT(*) FROM audit_events WHERE action='retry_discovery'").fetchone()[0] == 0


@pytest.mark.parametrize('limit,offset', [(0, 0), (1001, 0), (True, 0), (10, -1)])
def test_coverage_rejects_invalid_window_even_without_database(tmp_path, limit, offset):
    path = tmp_path / 'task.yaml'
    path.write_text('source: {seeds: [https://example.org]}', encoding='utf-8')
    with pytest.raises(ValueError):
        RecoveryCenter(load_config(path)).coverage(limit, offset=offset)


def test_prior_discovery_without_inventory_is_unknown_not_complete(tmp_path):
    with StateStore(tmp_path / 'state.sqlite3') as state:
        run_id = state.start_run('coverage', 'task.yaml')
        state.save_checkpoint(run_id, 'discover', 'step:unrecorded', {'stop_reason': 'depth_limit'})
        report = state.discovery_coverage(run_id)
        assert report['unrecorded_discovery_steps'] == 1
        assert report['observed_traversal'] == 'unknown' and report['site_coverage'] == 'unknown'
        with pytest.raises(ValueError, match='does not exist'):
            state.discovery_coverage('missing')


def test_cli_and_saved_task_actions_use_the_actual_discovery_ledger(site, tmp_path, capsys):
    import hashlib

    from omnicrawler.cli import main
    from omnicrawler.services.task_tools import TaskAction, execute

    path = task(tmp_path, site)
    run = ApplicationService(path).run()
    main(['recovery', '--config', str(path), 'coverage', '--run-id', run['run_id'], '--limit', '1'])
    payload = json.loads(capsys.readouterr().out)
    assert payload['known_discovery_gaps'] == 4 and len(payload['gap_paths']) == 1
    assert payload["coverage_at_run_end"]["known_discovery_gaps"] == 4
    assert "gap_paths" not in payload["coverage_at_run_end"]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    report = execute(TaskAction('coverage', path, digest, {'run_id': run['run_id']}))
    assert report['known_discovery_gaps'] == 4
    assert report["coverage_at_run_end"] == payload["coverage_at_run_end"]
    with pytest.raises(ValueError, match='确认'):
        execute(TaskAction('retry-discovery', path, digest, {'fingerprints': [report['gap_paths'][0]['parent_fingerprint']]}))


def test_protected_manual_value_does_not_cut_off_link_discovery(site, tmp_path):
    from omnicrawler.core.models import FetchResult
    from omnicrawler.pipeline import Pipeline

    path = task(tmp_path, site)
    initial = ApplicationService(path).run()
    config = load_config(path)
    config.raw['crawl']['max_depth'] = 2
    config.raw['incremental']['skip_unchanged'] = False
    with Pipeline(config) as pipeline:
        record_id = pipeline.state.rows('SELECT record_id FROM records')[0]['record_id']
        pipeline.state.edit_record(record_id, 'title', 'Reviewed')
        row = pipeline.state.conn.execute('SELECT * FROM frontier').fetchone()
        request = pipeline.state._row_to_request(row)
        archive = pipeline.state.rows('SELECT raw_path FROM responses')[0]['raw_path']
        response = FetchResult(request, request.url, 200, {'content-type': 'text/html'}, Path(archive).read_bytes(), 0)
        pipeline._handle_result(initial['run_id'], response, 2)
        saved = json.loads(pipeline.state.rows('SELECT data_json FROM records WHERE record_id=?', (record_id,))[0]['data_json'])
        assert saved['title'] == 'Reviewed'
        assert pipeline.state.checkpoint(initial['run_id'], 'reprocess_candidate', request.fingerprint) is not None
        assert pipeline.state.pending_count() == 2, 'protecting a manual field must not lose discovered pages'


def test_redacted_parent_identity_cannot_produce_a_false_queued_report(site, tmp_path):
    from omnicrawler.core.models import CrawlRequest

    path = task(tmp_path, site, depth=2)
    center = RecoveryCenter(load_config(path))
    parent = CrawlRequest(f'http://127.0.0.1:{site.server_port}/', headers={'Authorization': 'test-only-credential'})
    child = CrawlRequest(parent.url + 'a')
    with StateStore(center.database) as state:
        run_id = state.start_run('discovery-coverage', str(path))
        state.enqueue(parent)
        state.mark_done(parent.fingerprint)
        state.save_discovery_edges(run_id, parent.fingerprint, [{'fingerprint': child.fingerprint,
            'url': child.url, 'decision': 'depth_limit', 'parent_fingerprint': parent.fingerprint}])
    with pytest.raises(ValueError, match='redacted headers'):
        center.retry_discovery([parent.fingerprint], run_id=run_id)
    with StateStore(center.database) as state:
        assert state.pending_count() == 0
        assert not state.rows("SELECT * FROM audit_events WHERE action='retry_discovery'")

@pytest.mark.parametrize(('depth', 'pages', 'unfinished', 'gaps'), [(2, 1, 2, 2), (0, 100, 0, 4)])
def test_status_and_portable_handoff_preserve_run_end_gaps(site, tmp_path, capsys, depth, pages, unfinished, gaps):
    from omnicrawler.cli import main
    from omnicrawler.services.delivery_bundle import create_bundle, verify_bundle

    path = task(tmp_path, site, depth=depth, pages=pages)
    run = ApplicationService(path).run()
    assert run['status'] == 'succeeded'
    assert run['coverage']['workspace_unfinished_requests'] == unfinished
    assert run['coverage']['known_discovery_gaps'] == gaps
    database = load_config(path).workspace / 'state.sqlite3'
    with StateStore(database) as state:
        # A later queue operation must not rewrite the last run's result.
        for request in state.claim(10):
            state.mark_done(request.fingerprint)
        assert state.pending_count() == 0

    manifest = create_bundle(database, tmp_path / 'records.zip', run['run_id'], ['title'])
    assert verify_bundle(tmp_path / 'records.zip')['ok']
    assert manifest['run'] == {'id': run['run_id'], 'status': 'succeeded', 'coverage': 'partial'}
    main(['--json', 'status', '-c', str(path)])
    crawl = json.loads(capsys.readouterr().out)['crawl']
    assert crawl['totals']['frontier'].get('pending', 0) == 0
    at_end = crawl['coverage_at_run_end']
    assert (at_end['observed_traversal'], at_end['site_coverage']) == ('partial', 'unknown')
    assert at_end['workspace_unfinished_requests'] == unfinished and at_end['known_discovery_gaps'] == gaps
    assert 'gap_paths' not in at_end
    main(['status', '-c', str(path), '--format', 'text'])
    output = capsys.readouterr().out
    assert '运行结束时' in output and '全站覆盖未知' in output
    assert f'已知遗漏链接 {gaps}' in output and f'当时工作区未完成请求 {unfinished}' in output


def test_status_reports_exhausted_observed_paths_not_an_entire_site(site, tmp_path, capsys):
    from omnicrawler.commands import run_status
    from omnicrawler.core.models import CrawlRequest
    from omnicrawler.services.delivery_bundle import create_bundle

    path = task(tmp_path, site, depth=1)
    raw = yaml.safe_load(path.read_text(encoding='utf8'))
    raw['source']['seeds'][0] += 'a'  # this fixture page has no outbound links
    path.write_text(yaml.safe_dump(raw), encoding='utf8')
    run = ApplicationService(path).run()
    assert run['coverage']['observed_traversal'] == 'observed_paths_exhausted'
    database = load_config(path).workspace / 'state.sqlite3'
    with StateStore(database) as state:
        state.enqueue(CrawlRequest(f'http://127.0.0.1:{site.server_port}/later'))
    crawl = run_status.execute(str(path), output_format='text')['crawl']
    assert crawl['totals']['frontier']['pending'] == 1
    assert crawl['coverage_at_run_end']['workspace_unfinished_requests'] == 0
    assert crawl['coverage_at_run_end']['observed_traversal'] == 'observed_paths_exhausted'
    assert '已走完已观察到的路径；全站覆盖未知' in capsys.readouterr().out
    receipt = create_bundle(database, tmp_path / 'records.zip', run['run_id'], ['title'])['run']
    assert receipt['coverage'] == 'not_asserted'


@pytest.mark.parametrize(('override', 'left'), [(0, 1), (1, 2)])
def test_export_preserves_actual_run_budget_and_queue_after_later_changes(site, tmp_path, override, left):
    path = task(tmp_path, site, depth=2, pages=100)
    service = ApplicationService(path)
    run = service.run(max_pages=override)
    assert run['status'] == 'succeeded'
    assert run['processed'] == override
    with StateStore(load_config(path).workspace / 'state.sqlite3') as state:
        for request in state.claim(10):
            state.mark_done(request.fingerprint)
        assert state.pending_count() == 0
    repeat = service.export(run_id=run['run_id'])
    for delivery in (run['export']['delivery'], repeat['delivery']):
        assert delivery['frontier_pending'] == left
        assert delivery['budget_exhausted'] is True
        assert delivery['effective_max_pages'] == override


def test_unrelated_inventory_cannot_mask_a_missing_parent_even_in_the_same_run(tmp_path):
    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("coverage", "task.yaml")
        other = state.start_run("coverage", "task.yaml")
        state.save_checkpoint(run, "discover", "step:page-A", {})
        state.save_checkpoint(run, "discover", "step:page-B", {})
        state.save_discovery_edges(run, "page-A", [])
        state.save_discovery_edges(run, "unrelated", [])
        state.save_discovery_edges(other, "page-B", [])
        for invalid in (None, {"observed_edges": False}, {"observed_edges": -1}, {"other": 0}):
            if invalid is not None:
                state.save_checkpoint(run, "discovery_inventory", "page-B", invalid, status="recorded")
            report = state.discovery_coverage(run)
            assert report["unrecorded_discovery_steps"] == 1
            assert report["observed_traversal"] == report["site_coverage"] == "unknown"
            assert "coverage_at_run_end" not in report
        with state.conn:
            state.conn.execute("UPDATE stage_checkpoints SET payload_json='{' WHERE run_id=? "
                               "AND stage='discovery_inventory' AND idempotency_key='page-B'", (run,))
        assert state.discovery_coverage(run)["unrecorded_discovery_steps"] == 1
        state.save_checkpoint(run, "discovery_inventory", "page-B", {"observed_edges": 0}, status="failed")
        assert state.discovery_coverage(run)["unrecorded_discovery_steps"] == 1
        state.save_checkpoint(run, "discovery_inventory", "page-B", {"observed_edges": 0}, status="recorded")
        report = state.discovery_coverage(run)
        assert report["unrecorded_discovery_steps"] == 0
        assert report["observed_traversal"] == "observed_paths_exhausted"
        assert report["site_coverage"] == "unknown"


def test_coverage_projects_only_matching_run_end_facts_and_does_not_rewrite_them(tmp_path):
    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("coverage", "task.yaml")
        state.finish_run(run, "succeeded", {"coverage": {
            "run_id": run, "observed_traversal": "partial", "site_coverage": "complete",
            "known_discovery_gaps": 7, "workspace_unfinished_requests": 0,
            "failed_discovery_steps": True, "historical_gap_paths": -2,
            "gap_paths": [{"url": "PRIVATE"}], "raw": "PRIVATE",
        }, "other": "PRIVATE"})

        def stored_summary():
            return state.conn.execute("SELECT summary_json FROM runs WHERE run_id=?", (run,)).fetchone()[0]

        before = stored_summary()
        report = state.discovery_coverage(run)
        assert report["coverage_at_run_end"] == {
            "observed_traversal": "partial", "site_coverage": "unknown",
            "known_discovery_gaps": 7, "workspace_unfinished_requests": 0,
        }
        assert report["known_discovery_gaps"] == 0 and "PRIVATE" not in json.dumps(report)
        assert stored_summary() == before
        for invalid in ('{"coverage":', '{}', 'null', json.dumps({"coverage": json.loads(before)["coverage"] | {"run_id": "foreign"}}),
                        json.dumps({"coverage": json.dumps(json.loads(before)["coverage"])})):
            with state.conn:
                state.conn.execute("UPDATE runs SET summary_json=? WHERE run_id=?", (invalid, run))
            report = state.discovery_coverage(run)
            assert report["coverage_at_run_end"] == {"observed_traversal": "unknown", "site_coverage": "unknown"}
            assert "PRIVATE" not in json.dumps(report) and stored_summary() == invalid
