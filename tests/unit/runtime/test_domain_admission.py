from omnicrawler.core.models import CrawlRequest
from omnicrawler.runtime.live_concurrency import DomainAdmission
from omnicrawler.state import StateStore


def test_rate_limited_host_does_not_reduce_healthy_hosts():
    admission = DomainAdmission(4)
    admission.observe(0.1, domain="slow", failed=True, rate_limited=True)
    assert admission.domain_limit("slow") == 3
    assert admission.domain_limit("healthy") == 4
    assert admission.current == 4
    for _ in range(32):
        admission.observe(2, domain="slow")
    assert admission.domain_limit("slow") == 4


def test_fair_claim_respects_domain_capacity_and_rotates(tmp_path):
    with StateStore(tmp_path / "state.sqlite3") as state:
        for index in range(20):
            state.enqueue(CrawlRequest(f"https://large.example/{index}"))
        state.enqueue(CrawlRequest("https://small.example/one"))
        def scope(url: str) -> str:
            return url.split("/")[2]
        first = state.claim(1, domain_scope=scope, domain_capacity=lambda _: 1)
        assert scope(first[0].url) == "large.example"
        second = state.claim(1, domain_scope=scope, domain_capacity=lambda _: 1)
        assert scope(second[0].url) == "small.example"
        blocked = state.claim(3, domain_scope=scope, domain_capacity=lambda _: 0)
        assert blocked == []
        assert state.pending_count() == 19


def test_machine_pressure_cannot_be_undone_by_fast_responses():
    admission = DomainAdmission(4, per_domain=2)
    assert admission.observe(0, resource_pressure=True) == 3
    for i in range(64):
        assert admission.observe(0.01, domain=f"other-{i}") == 3
    admission.observe(0.1, domain="limited", failed=True, rate_limited=True)
    assert admission.current == 3
    assert admission.domain_limit("limited") == 1
    assert admission.domain_limit("other-0") == 2


def test_recovery_requires_new_machine_and_response_windows(monkeypatch):
    from types import SimpleNamespace

    from omnicrawler.runtime import live_concurrency

    now = 10.0
    monkeypatch.setattr(live_concurrency, "time", SimpleNamespace(monotonic=lambda: now))
    admission = DomainAdmission(3, per_domain=2)

    def sample(value, elapsed=1.0):
        nonlocal now
        now += elapsed
        return admission.observe_machine_pressure(value)

    def successful(n):
        for _ in range(n):
            admission.observe(0.05, domain="fast")
        return admission.current

    assert sample(True) == 2
    assert sample(True) == sample(True) == 1
    assert sample(False) == sample(False, 0.05) == successful(16) == 1  # Same observation interval.
    assert sample(None) == sample(False) == successful(16) == 1
    assert sample(False) == successful(7) == 1
    assert sample(None) == successful(32) == 1  # Interrupted streak cannot be banked.
    assert sample(False) == sample(False) == successful(7) == 1
    assert successful(1) == 2
    assert successful(32) == 2  # At most one step per healthy machine window.
    assert sample(False) == 2
    assert sample(True) == 1
    assert successful(16) == 1
    assert sample(False) == sample(False) == 1
    now += 10  # No fresh probe: stale clearance is not sufficient.
    assert successful(12) == 1
    for expected in (2, 3):
        assert sample(False) == sample(False) == expected - 1
        assert successful(8) == expected
    assert successful(64) == 3
    assert admission.domain_limit("fast") == 2
    assert not admission.machine_pressure["hold"]
    assert admission.global_control.observe(0.05, rate_limited=True) == 2
    assert successful(8) == 3  # The prior machine episode no longer gates network recovery.


def test_no_pressure_and_manual_caps_preserve_configured_behavior(tmp_path):
    from omnicrawler.core.config import AppConfig
    from omnicrawler.runtime.live_concurrency import admission_from_tuning
    from omnicrawler.runtime.resource_profiles import effective_concurrency

    for enabled in (False, True):
        raw = {"resources": {"adaptive_concurrency": enabled},
               "crawl": {"concurrency": 2, "per_domain_concurrency": 1},
               "http": {"delay_seconds": 1.25}}
        config = AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path)
        cap = effective_concurrency(config, config.section("crawl")["concurrency"])
        admission = admission_from_tuning(config, cap)
        for pressure in (None, False, None, False):
            assert admission.observe_machine_pressure(pressure) == 2
            for _ in range(8):
                assert admission.observe(0.01, domain="fast") == 2
        assert admission.maximum == 2 and admission.domain_limit("fast") == 1
        assert admission.audit == []
        assert config.section("http")["delay_seconds"] == 1.25
        if not enabled:
            assert admission.observe_machine_pressure(True) == 2
            assert admission.audit == []


def test_network_reduction_needs_no_machine_clearance_or_probe():
    admission = DomainAdmission(3)
    # A network-side reduction is not evidence of pressure on this machine.
    assert admission.global_control.observe(0.05, rate_limited=True) == 2
    for _ in range(7):
        assert admission.observe(0.05, domain="fast") == 2
    assert admission.observe_machine_pressure(None) == 2
    assert admission.observe(0.05, domain="fast") == 3
    assert admission.machine_pressure["unknown_samples"] == 1
