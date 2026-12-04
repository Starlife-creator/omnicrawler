"""Notification noise controls preserve observations and survive restarts."""
import json

from omnicrawler.core.models import ExtractedRecord
from omnicrawler.state import StateStore


def _observe(store, price, policy, *, run=None, task="task"):
    run = run or store.start_run("Products", "task.yaml", task_id=task)
    notice = {"rule_id": task, "target_id": "webhook:test", "config_sha256": "a" * 64, "policy": policy}
    changes = store.track_semantic_changes(
        run, [ExtractedRecord("https://example.test/item", "item", {"id": 1, "price": price})],
        identity_fields=("id",), notification=notice,
    )
    return run, changes


def _pending(store):
    return [json.loads(row["body_json"]) for row in store.rows(
        "SELECT body_json FROM target_deliveries WHERE status='pending' ORDER BY rowid")]


def test_small_changes_accumulate_against_last_enqueued_value(tmp_path):
    policy = {"fields": {"price": {"minimum_absolute_change": 10}}}
    with StateStore(tmp_path / "state.sqlite3") as store:
        _observe(store, 100, policy)
        _observe(store, 99, policy)
        _observe(store, 95, policy)
        assert _pending(store) == []
        _observe(store, 89, policy)
        notice = _pending(store)[0]
        assert notice["details"]["before"]["price"] == 100
        assert notice["details"]["after"]["price"] == 89
        assert len(store.rows("SELECT * FROM entity_observations")) == 4
        assert len(store.rows("SELECT * FROM semantic_changes WHERE baseline=0")) == 3


def test_confirmation_requires_distinct_observation_runs_after_reopen(tmp_path):
    policy = {"confirmations": 2}
    path = tmp_path / "state.sqlite3"
    with StateStore(path) as store:
        _observe(store, 100, policy)
        run, _ = _observe(store, 80, policy)
        _observe(store, 80, policy, run=run)
        assert _pending(store) == []
    with StateStore(path) as store:
        _observe(store, 80, policy)
        assert len(_pending(store)) == 1
        _observe(store, 80, policy)
        assert len(_pending(store)) == 1


def test_cooldown_merges_latest_difference_without_losing_facts(tmp_path, monkeypatch):
    from omnicrawler.state import state_store_records

    policy = {"cooldown_seconds": 60}
    clock = ["2026-10-06T00:00:00+00:00"]
    monkeypatch.setattr(state_store_records, "utcnow", lambda: clock[0])
    with StateStore(tmp_path / "state.sqlite3") as store:
        _observe(store, 100, policy)
        _observe(store, 80, policy)
        clock[0] = "2026-10-06T00:00:10+00:00"
        _observe(store, 70, policy)
        assert len(_pending(store)) == 1
        clock[0] = "2026-10-06T00:01:01+00:00"
        _observe(store, 70, policy)
        assert len(_pending(store)) == 2
        assert _pending(store)[-1]["details"]["before"]["price"] == 80
        assert _pending(store)[-1]["details"]["after"]["price"] == 70
        assert len(store.rows("SELECT * FROM entity_observations")) == 4


def test_relative_zero_baseline_is_explicitly_suppressed(tmp_path):
    policy = {"fields": {"price": {"minimum_relative_change": 0.1}}}
    with StateStore(tmp_path / "state.sqlite3") as store:
        _observe(store, 0, policy)
        _observe(store, 5, policy)
        assert _pending(store) == []
        row = store.rows("SELECT status,body_json FROM target_deliveries")[0]
        assert row["status"] == "suppressed"
        assert json.loads(row["body_json"])["suppression_reason"] == "relative_baseline_zero"


def test_watched_boolean_to_zero_change_is_retained_and_notified(tmp_path):
    policy = {"fields": {"price": {}}}
    with StateStore(tmp_path / "state.sqlite3") as store:
        _observe(store, False, policy)
        _, changes = _observe(store, 0, policy)
        assert changes[0]["modified_fields"] == ("price",)
        notice = _pending(store)[0]
        assert notice["details"]["before"]["price"] is False
        assert type(notice["details"]["after"]["price"]) is int


def test_naive_last_enqueued_at_does_not_break_the_observation(tmp_path):
    """★★ 持久化面里**不带时区**的 `last_enqueued_at` 不能把整条记录写入打断。

    实测（2026-12-04）：把 stage_checkpoints 里的 `last_enqueued_at` 改成
    `2026-12-04T09:59:00`（模拟旧版本 / 手改 / 外部工具写的值），下一次观测直接

        TypeError: can't subtract offset-naive and offset-aware datetimes

    而这一行没有 try/except ⇒ 异常打断 `track_semantic_changes` 的事务：
    用户看到的是「这一轮抓到的记录没进库」，不是「时间戳格式不对」。
    `change_detector` 的基线恢复 2026-12-02 已经修过同一形态，这里是遗漏的那一处。
    """
    policy = {"cooldown_seconds": 60}
    path = tmp_path / "state.sqlite3"
    with StateStore(path) as store:
        _observe(store, 100, policy)
        _observe(store, 80, policy)
        rows = store.rows(
            "SELECT run_id,idempotency_key,payload_json FROM stage_checkpoints "
            "WHERE stage='record_notification_policy'"
        )
        touched = 0
        for row in rows:
            payload = json.loads(row["payload_json"])
            if payload.get("last_enqueued_at"):
                payload["last_enqueued_at"] = payload["last_enqueued_at"].replace("+00:00", "").replace(".000000", "")
                store.conn.execute(
                    "UPDATE stage_checkpoints SET payload_json=? WHERE run_id=? AND idempotency_key=? "
                    "AND stage='record_notification_policy'",
                    (json.dumps(payload), row["run_id"], row["idempotency_key"]),
                )
                touched += 1
        store.conn.commit()
        assert touched, "用例前提不成立：没有任何带 last_enqueued_at 的检查点"

        # 旧实现在这里抛 TypeError；修好后必须正常落一条观测。
        _observe(store, 70, policy)
        assert len(store.rows("SELECT * FROM entity_observations")) == 3


def test_confirmation_uses_same_numeric_semantics_as_changes(tmp_path):
    policy = {"confirmations": 2}
    with StateStore(tmp_path / "state.sqlite3") as store:
        _observe(store, 100, policy)
        _observe(store, 80, policy)
        _observe(store, 80.0, policy)
        assert len(_pending(store)) == 1
