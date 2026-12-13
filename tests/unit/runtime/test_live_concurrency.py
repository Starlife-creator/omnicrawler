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


def test_pressure_sample_invalid_percentages_never_count_as_clearance(monkeypatch):
    import sys
    from types import SimpleNamespace

    from omnicrawler.runtime.live_concurrency import local_resource_pressure

    source = SimpleNamespace(Error=OSError, virtual_memory=lambda: SimpleNamespace(percent=memory),
                             cpu_percent=lambda interval: cpu)
    monkeypatch.setitem(sys.modules, "psutil", source)
    for bad in (float("nan"), float("inf"), float("-inf"), -1, 101, True, None, "0"):
        memory, cpu = bad, 0
        assert local_resource_pressure() is None, bad
        memory, cpu = 0, bad
        assert local_resource_pressure() is None, bad
    memory, cpu = 0, 0
    assert local_resource_pressure() is False
    memory, cpu = 90, None
    assert local_resource_pressure() is True
    memory, cpu = None, 95
    assert local_resource_pressure() is True
    source.virtual_memory = lambda: SimpleNamespace()
    cpu = 0
    assert local_resource_pressure() is None


def test_pressure_sample_partial_bytes_can_prove_pressure_but_cannot_prove_clearance(monkeypatch):
    import sys
    from types import SimpleNamespace

    from omnicrawler.runtime.live_concurrency import local_resource_pressure

    class GoneError(OSError):
        pass

    def denied():
        raise PermissionError

    child = SimpleNamespace(pid=2, memory_info=denied)
    owner = SimpleNamespace(pid=1, memory_info=lambda: SimpleNamespace(rss=resident),
                            children=lambda recursive: [child, child])
    source = SimpleNamespace(Error=OSError, NoSuchProcess=GoneError, Process=lambda: owner,
                             virtual_memory=lambda: SimpleNamespace(percent=0), cpu_percent=lambda interval: 0)
    monkeypatch.setitem(sys.modules, "psutil", source)
    resident = 84
    assert local_resource_pressure(100) is None
    resident = 85
    assert local_resource_pressure(100) is True
    resident = 0
    child.memory_info = lambda: SimpleNamespace(rss=other)
    for other in (None, -1, True, "12", float("nan"), float("inf")):
        assert local_resource_pressure(100) is None, other
    other = 50
    assert local_resource_pressure(100) is False  # A repeated PID is not another resident process.
    other = 85
    assert local_resource_pressure(100) is True
    other = 0
    assert local_resource_pressure(100) is False


def test_pressure_sample_loss_resets_machine_clearance_not_per_host_limits(monkeypatch):
    import sys
    from types import SimpleNamespace

    from omnicrawler.runtime import live_concurrency as live

    now = 1.0
    source = SimpleNamespace(Error=OSError, virtual_memory=lambda: SimpleNamespace(percent=0),
                             cpu_percent=lambda interval: cpu)
    monkeypatch.setitem(sys.modules, "psutil", source)
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: now))
    admission = live.DomainAdmission(3, per_domain=2)
    admission.observe(0.1, domain="limited", rate_limited=True)
    for reading, expected in [(99, 2), (0, 2), (float("nan"), 2), (0, 2), (0, 3)]:
        now += 1
        cpu = reading
        admission.observe_machine_pressure(live.local_resource_pressure())
        for _ in range(8):
            admission.observe(0.05, domain="healthy")
        assert admission.current == expected
        assert admission.domain_limit("limited") == 1
    assert admission.machine_pressure["unknown_samples"] == 1
    assert not admission.machine_pressure["hold"]
