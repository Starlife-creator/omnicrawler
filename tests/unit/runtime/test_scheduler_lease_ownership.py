from omnicrawler.runtime.scheduler import ScheduleStore


def test_renewed_lease_and_stale_finish_cannot_overwrite_new_owner(tmp_path):
    config = tmp_path / "task.yaml"
    config.write_text("project: {}", encoding="utf-8")
    database = tmp_path / "schedules.sqlite"
    with ScheduleStore(database) as owner, ScheduleStore(database) as other:
        job = owner.add("demo", config, 60, start_at=100)
        first = owner.claim_due(now=100, lease_seconds=30)[0]["lease_token"]
        assert owner.renew_claim(job, first, now=125, lease_seconds=30)
        assert other.claim_due(now=131, lease_seconds=30) == []
        second = other.claim_due(now=160, lease_seconds=30)[0]["lease_token"]
        assert second != first
        assert not owner.finish(job, ok=True, now=161, lease_token=first)
        assert not owner.defer(job, "old owner", lease_token=first)
        assert not owner.renew_claim(job, first, now=161)
        assert other.list()[0]["lease_token"] == second
        assert other.finish(job, ok=True, now=162, lease_token=second)
        assert other.list()[0]["next_run_at"] == 222


def test_due_runner_renews_while_executor_is_busy(tmp_path):
    import threading

    config = tmp_path / "task.yaml"
    config.write_text("project: {}", encoding="utf-8")
    database = tmp_path / "schedules.sqlite"
    started = threading.Event()
    release = threading.Event()
    output = []

    def executor(_path):
        started.set()
        assert release.wait(10)
        return "finished"

    with ScheduleStore(database) as owner, ScheduleStore(database) as other:
        owner.add("busy", config, 60)
        worker = threading.Thread(target=lambda: output.extend(owner.run_due(executor, lease_seconds=3)))
        worker.start()
        try:
            assert started.wait(5)
            assert not release.wait(3.4)
            assert other.claim_due() == []
        finally:
            release.set()
            worker.join(12)
        assert not worker.is_alive()
        assert output and output[0]["ok"]
