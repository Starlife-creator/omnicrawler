from omnicrawler.runtime.live_concurrency import LiveConcurrency


def test_rate_limits_lower_admission_and_healthy_window_recovers_within_cap():
    control = LiveConcurrency(4)
    assert control.observe(0.2, rate_limited=True) == 3
    for _ in range(24):
        control.observe(0.2)
    assert control.current == 4
    assert control.audit[0]["reason"]
    for _ in range(30):
        control.observe(0.2, resource_pressure=True)
    assert control.current == 1
    assert all(1 <= entry["after"] <= 4 for entry in control.audit)


def test_disabled_controller_preserves_requested_admission():
    control = LiveConcurrency(3, enabled=False)
    assert control.observe(20, failed=True, resource_pressure=True) == 3
    assert control.audit == []


def test_missing_or_denied_probe_is_unknown_not_healthy(monkeypatch):
    import sys
    from types import SimpleNamespace

    from omnicrawler.runtime.live_concurrency import local_resource_pressure

    class DeniedError(Exception):
        pass

    def unavailable():
        raise DeniedError

    monkeypatch.setitem(sys.modules, "psutil", None)
    assert local_resource_pressure() is None
    psutil = SimpleNamespace(Error=DeniedError, Process=unavailable, virtual_memory=lambda: SimpleNamespace(percent=50),
                             cpu_percent=lambda interval: 20)
    monkeypatch.setitem(sys.modules, "psutil", psutil)
    assert local_resource_pressure() is False
    assert local_resource_pressure(1024) is None
    psutil.cpu_percent = lambda interval: 95
    assert local_resource_pressure(1024) is True
    psutil.virtual_memory = unavailable
    assert local_resource_pressure() is None


def test_tree_pressure_threshold_uses_parent_and_children(monkeypatch):
    import sys
    from types import SimpleNamespace

    from omnicrawler.runtime.live_concurrency import local_resource_pressure

    child = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=25))
    owner = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=60), children=lambda recursive: [child])
    psutil = SimpleNamespace(Process=lambda: owner, virtual_memory=lambda: SimpleNamespace(percent=20),
                             cpu_percent=lambda interval: 15)
    monkeypatch.setitem(sys.modules, "psutil", psutil)
    assert local_resource_pressure(100) is True
    assert local_resource_pressure(101) is False


def test_unreadable_child_is_unknown_but_exited_child_is_not_resident(monkeypatch):
    import sys
    from types import SimpleNamespace

    from omnicrawler.runtime.live_concurrency import local_resource_pressure

    class ProbeError(Exception):
        pass

    class ExitedError(ProbeError):
        pass

    class AccessDeniedError(ProbeError):
        pass

    def unreadable():
        raise failure

    child = SimpleNamespace(memory_info=unreadable)
    owner = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=60), children=lambda recursive: [child])
    psutil = SimpleNamespace(Process=lambda: owner, virtual_memory=lambda: SimpleNamespace(percent=20),
                             cpu_percent=lambda interval: 15, Error=ProbeError, NoSuchProcess=ExitedError)
    monkeypatch.setitem(sys.modules, "psutil", psutil)
    failure = AccessDeniedError()
    assert local_resource_pressure(100) is None
    failure = ExitedError()
    assert local_resource_pressure(100) is False
