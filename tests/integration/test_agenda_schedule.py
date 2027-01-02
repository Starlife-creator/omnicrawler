"""Agenda watch intents drive the production due-scheduler and idempotent outbox."""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from omnicrawler.commands.schedule import execute
from omnicrawler.runtime.scheduler import ScheduleStore

from .test_agenda_preview import _collect, _sample


def _outbox(db: Path, schedule_id: str):
    with ScheduleStore(db) as store:
        return [dict(row) for row in store.conn.execute(
            "SELECT intent_id,state,next_check_at FROM schedule_outbox WHERE schedule_id=? ORDER BY seq",
            (schedule_id,),
        )]


def test_run_due_maps_agenda_intents_and_closes_idempotently(tmp_path: Path, monkeypatch) -> None:
    rule, rows = _sample()
    cfg, ids = _collect(tmp_path, rule, rows[:2])
    db = tmp_path / 'schedules.sqlite3'
    with ScheduleStore(db) as store:
        sid = store.add('agenda-watch', cfg, 60, start_at=time.time() - 1)
    (tmp_path / 'input.json').write_text(json.dumps({'items': [rows[1]]}), encoding='utf-8')
    monkeypatch.chdir(tmp_path)
    first = execute('run-due', database=str(db), limit=1)
    assert len(first['results']) == 1 and first['results'][0]['status'] == 'succeeded'
    intent = first['results'][0]['result']['schedule_intent']['intents'][-1]
    assert intent['state'] == 'waiting' and intent['next_check_at']
    with ScheduleStore(db) as store:
        row = next(item for item in store.list() if item['schedule_id'] == sid)
        assert row['enabled'] == 1
        assert abs(row['next_run_at'] - datetime.fromisoformat(intent['next_check_at']).timestamp()) < 1e-3
        assert store.conn.execute(
            "SELECT COUNT(*) FROM schedule_outbox WHERE schedule_id=? AND intent_id=? AND state='waiting'",
            (sid, intent['id']),
        ).fetchone()[0] == 1
    # Bring the schedule due again and deliver the qualified agenda material.
    with ScheduleStore(db) as store:
        store.conn.execute('UPDATE schedules SET next_run_at=? WHERE schedule_id=?', (time.time() - 1, sid))
        store.conn.commit()
    (tmp_path / 'input.json').write_text(json.dumps({'items': [rows[2]]}), encoding='utf-8')
    second = execute('run-due', database=str(db), limit=1)
    assert len(second['results']) == 1 and second['results'][0]['status'] == 'succeeded'
    closing = second['results'][0]['result']['schedule_intent']['intents'][-1]
    assert closing['state'] == 'matched' and closing['next_check_at'] is None
    with ScheduleStore(db) as store:
        row = next(item for item in store.list() if item['schedule_id'] == sid)
        assert row['enabled'] == 0 and row['last_status'] == 'agenda_matched'
    events = _outbox(db, sid)
    assert [(item['state']) for item in events] == ['waiting', 'matched']
    assert len({(item['intent_id'], item['state']) for item in events}) == 2
    # Disabled schedules are not claimed again; no duplicate outbox rows.
    third = execute('run-due', database=str(db), limit=1)
    assert third['results'] == []
    assert _outbox(db, sid) == events


def test_expired_lease_cannot_overwrite_newer_intent_state(tmp_path: Path) -> None:
    cfg = tmp_path / 'job.yaml'
    cfg.write_text('project: {name: watch, task_id: watch}\n', encoding='utf-8')
    db = tmp_path / 'schedules.sqlite3'
    with ScheduleStore(db) as store:
        sid = store.add('lease-test', cfg, 60, start_at=1000.0)
        first = store.claim_due(now=1000.0, lease_seconds=5)[0]
        stale = store.claim_due(now=1006.0, lease_seconds=5)[0]
        old_intent = {'intents': [{'id': 'old-intent', 'state': 'withdrawn', 'next_check_at': None}],
                      'deadline_at': None}
        assert store._finish_status(sid, 'succeeded', error='', now=1006.0,
                                    lease_token=first['lease_token'], intent=old_intent) is False
        new_intent = {'intents': [{'id': 'new-intent', 'state': 'withdrawn', 'next_check_at': None}],
                      'deadline_at': None}
        assert store._finish_status(sid, 'succeeded', error='', now=1006.0,
                                    lease_token=stale['lease_token'], intent=new_intent) is True
        row = next(item for item in store.list() if item['schedule_id'] == sid)
        assert row['enabled'] == 0
        rows = [dict(r) for r in store.conn.execute(
            'SELECT intent_id,state FROM schedule_outbox WHERE schedule_id=?', (sid,))]
        assert rows == [{'intent_id': 'new-intent', 'state': 'withdrawn'}]
