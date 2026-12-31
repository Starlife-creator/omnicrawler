from __future__ import annotations

import json
import shutil
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.quality.delivery_privacy import DeliveryPrivacy
from omnicrawler.services import delivery_branches
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.delivery_views import DeliveryView, load_view, save_view
from omnicrawler.services.workspace import WorkspaceManager
from omnicrawler.services.workspace_import import import_package


def rule(path, op, value):
    return {'path': [path], 'op': op, 'value': value}


def _parent(tmp_path: Path):
    folder = tmp_path / 'parent'
    folder.mkdir()
    rows = [
        {'in_stock': True, 'days': 2, 'price': 25},
        {'in_stock': False, 'days': 4, 'price': 70},
        {},
        {'in_stock': 0, 'days': '3', 'price': False},
        {'in_stock': None, 'days': 0, 'price': 0},
    ]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == '/robots.txt':
                body = b'User-agent: *\nAllow: /\n'
                content_type = 'text/plain'
            else:
                body = json.dumps(rows).encode()
                content_type = 'application/json'
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        config = folder / 'task.json'
        config.write_text(json.dumps({
            'project': {'name': 'branch-parent', 'workspace': 'work', 'task_id': 'branch-parent', 'root': '.'},
            'source': {'kind': 'rest', 'seeds': [f'http://127.0.0.1:{server.server_port}/items']},
            'http': {'allow_private_network': True, 'delay_seconds': 0, 'retries': 0, 'timeout_seconds': 10},
            'crawl': {'max_pages': 1, 'same_host': True, 'concurrency': 1},
            'extract': {'mode': 'json', 'item_path': '$[*]', 'fields': {
                'in_stock': {'path': 'in_stock'}, 'days': {'path': 'days'}, 'price': {'path': 'price'}}},
            'outputs': {'jsonl': True, 'csv': False, 'xlsx': False},
        }), encoding='utf-8')
        run = ApplicationService(config).run()
        assert run['status'] == 'succeeded'
    finally:
        server.shutdown()
        server.server_close()
    view_dir = tmp_path / 'views'
    save_view(view_dir, DeliveryView('Products', ('in_stock', 'days', 'price')).to_dict())
    view = load_view(view_dir, 'Products')
    conditions = tmp_path / 'branches.json'
    conditions.write_text(json.dumps({'version': 1, 'branches': [
        {'name': 'All', 'conditions': []},
        {'name': 'Local', 'conditions': [rule('in_stock', 'eq', True)]},
        {'name': 'ThreeDays', 'conditions': [rule('days', 'lte', 3)]},
        {'name': 'Budget', 'conditions': [rule('price', 'lte', 50)]},
    ]}), encoding='utf-8')
    return config, run['run_id'], view, conditions


def test_materialize_four_persistent_branch_projects(tmp_path, monkeypatch):
    config_path, run_id, view, conditions = _parent(tmp_path)

    def blocked(*args, **kwargs):
        raise AssertionError('branch materialization must not use the network')

    original_connect = socket.socket.connect
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    config = load_config(config_path)
    database = config.workspace / 'state.sqlite3'
    before_config = config_path.read_bytes()
    before_db = database.read_bytes()
    destination = tmp_path / 'branches'
    result = delivery_branches.materialize_delivery_branches(
        database, run_id, view, conditions, destination,
        privacy=DeliveryPrivacy(), config=config)
    assert result['status'] == 'branches_materialized' and result['network_requests'] == 0
    assert result['parent_applied'] is False and result['package_sha256']
    assert config_path.read_bytes() == before_config and database.read_bytes() == before_db
    assert [b['branch'] for b in result['branches']] == ['All', 'Local', 'ThreeDays', 'Budget']
    expected = {'All': 5, 'Local': 1, 'ThreeDays': 2, 'Budget': 2}
    for child in result['branches']:
        child_path = Path(child['path'])
        assert child_path.is_dir()
        summary = json.loads((child_path / 'workspace' / 'branch' / 'summary.json').read_text(encoding='utf-8'))
        assert summary['records'] == expected[child['branch']] and summary['network_requests'] == 0
        lines = (child_path / 'workspace' / 'branch' / 'records.jsonl').read_text(encoding='utf-8').splitlines()
        assert len(lines) == summary['records']
        assert all(isinstance(json.loads(line), dict) for line in lines)
    child = Path(result['branches'][1]['path'])
    moved_pkg = tmp_path / 'moved.zip'
    moved = tmp_path / 'moved-child'
    WorkspaceManager(load_config(child / 'config.yaml')).package(moved_pkg, kind='complete')
    import_package(moved_pkg, moved)
    assert (moved / 'workspace' / 'branch' / 'summary.json').is_file()
    assert load_config(moved / 'config.yaml').workspace == (moved / 'workspace').resolve()
    shutil.rmtree(config_path.parent)
    assert all(Path(b['path']).is_dir() for b in result['branches'])
    monkeypatch.setattr(socket.socket, 'connect', original_connect)


def test_branch_materialize_rejects_existing_destination(tmp_path):
    config_path, run_id, view, conditions = _parent(tmp_path)
    config = load_config(config_path)
    database = config.workspace / 'state.sqlite3'
    destination = tmp_path / 'existing'
    destination.mkdir()
    with pytest.raises(FileExistsError):
        delivery_branches.materialize_delivery_branches(
            database, run_id, view, conditions, destination,
            privacy=DeliveryPrivacy(), config=config)


def test_branch_refresh_recomputes_from_child_run(tmp_path, capsys):
    from omnicrawler.cli import main

    rows = [
        {'in_stock': True, 'days': 2, 'price': 25},
        {'in_stock': False, 'days': 4, 'price': 70},
    ]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == '/robots.txt':
                body = b'User-agent: *\nAllow: /\n'
                content_type = 'text/plain'
            else:
                body = json.dumps(rows).encode()
                content_type = 'application/json'
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        folder = tmp_path / 'refresh-parent'
        folder.mkdir()
        config = folder / 'task.json'
        config.write_text(json.dumps({
            'project': {'name': 'refresh-parent', 'workspace': 'work', 'task_id': 'refresh-parent', 'root': '.'},
            'source': {'kind': 'rest', 'seeds': [f'http://127.0.0.1:{server.server_port}/items']},
            'http': {'allow_private_network': True, 'delay_seconds': 0, 'retries': 0, 'timeout_seconds': 10},
            'crawl': {'max_pages': 1, 'same_host': True, 'concurrency': 1},
            'extract': {'mode': 'json', 'item_path': '$[*]', 'fields': {
                'in_stock': {'path': 'in_stock'}, 'days': {'path': 'days'}, 'price': {'path': 'price'}}},
            'outputs': {'jsonl': True, 'csv': False, 'xlsx': False},
        }), encoding='utf-8')
        parent = ApplicationService(config).run()
        assert parent['status'] == 'succeeded'
        view_dir = tmp_path / 'views'
        save_view(view_dir, DeliveryView('Products', ('in_stock', 'days', 'price')).to_dict())
        view = load_view(view_dir, 'Products')
        conditions = tmp_path / 'branches.json'
        conditions.write_text(json.dumps({'version': 1, 'branches': [
            {'name': 'Local', 'conditions': [rule('in_stock', 'eq', True)]},
        ]}), encoding='utf-8')
        destination = tmp_path / 'branches'
        result = delivery_branches.materialize_delivery_branches(
            load_config(config).workspace / 'state.sqlite3', parent['run_id'], view, conditions,
            destination, privacy=DeliveryPrivacy(), config=load_config(config))
        child = Path(result['branches'][0]['path'])
        before_definition = (child / 'workspace' / 'branch' / 'definition.json').read_bytes()
        rows[:] = [
            {'in_stock': True, 'days': 2, 'price': 25},
            {'in_stock': True, 'days': 4, 'price': 70},
        ]
        child_run = ApplicationService(child / 'config.yaml').run()
        assert child_run['status'] == 'succeeded'
        main(['delivery', 'branch-refresh', '-c', str(child / 'config.yaml'), '--run-id', child_run['run_id']])
        refreshed = json.loads(capsys.readouterr().out)
        summary = json.loads((child / 'workspace' / 'branch' / 'summary.json').read_text(encoding='utf-8'))
        lines = (child / 'workspace' / 'branch' / 'records.jsonl').read_text(encoding='utf-8').splitlines()
        assert refreshed['status'] == 'branch_refreshed' and refreshed['counts']['matched'] == 2
        assert summary['records'] == 2 and summary['source_run_id'] == child_run['run_id']
        assert len(lines) == 2
        assert (child / 'workspace' / 'branch' / 'definition.json').read_bytes() == before_definition
    finally:
        server.shutdown()
        server.server_close()

