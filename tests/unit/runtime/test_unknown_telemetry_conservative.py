from omnicrawler.runtime.live_concurrency import DomainAdmission


def test_unknown_telemetry_falls_back_to_conservative_ceiling():
    admission = DomainAdmission(6)
    assert admission.current == 6
    assert admission.observe_machine_pressure(None) == 2
    state = admission.machine_pressure
    assert state["latest"] == "unknown" and state["hold"] is True
    assert admission.current == 2
    assert [item["after"] for item in admission.audit] == [5, 4, 3, 2]
    assert all("遥测" in item["reason"] for item in admission.audit)
    # A conservative ceiling is not permission to climb while telemetry is missing.
    for _ in range(32):
        admission.observe(0.01, domain="healthy")
    assert admission.current == 2


def test_unknown_telemetry_keeps_existing_small_cap_unchanged():
    admission = DomainAdmission(2)
    assert admission.observe_machine_pressure(None) == 2
    assert admission.machine_pressure["hold"] is False


def test_unknown_telemetry_is_not_used_to_recover_lower_cap():
    admission = DomainAdmission(4)
    admission.observe_machine_pressure(True)
    assert admission.current == 3
    assert admission.observe_machine_pressure(None) == 2
    assert admission.machine_pressure["unknown_samples"] == 1
