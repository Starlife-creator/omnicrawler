"""The offline evidence probe must never mislabel a relaxed worker as strict."""

from __future__ import annotations

import pytest

from tools.qa import strict_market_probe as probe


@pytest.mark.parametrize("policy", ["developer", "unexpected"])
def test_strict_probe_rejects_nondefault_signature_policy(tmp_path, monkeypatch, policy):
    trust = tmp_path / "test-public.pem"
    trust.touch()
    monkeypatch.setenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", policy)
    report = probe.run(tmp_path, trust)
    assert (report["status"], report["failed_stage"], report["stages"]) == ("failed", "strict_settings", [])


def test_strict_probe_refuses_relaxed_runtime_before_opening_a_package(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "resolve_runtime_backend", lambda _settings: ("auto", True))
    report = probe.run(tmp_path, tmp_path / "nonexistent.pem")
    assert (report["status"], report["failed_stage"]) == ("failed", "strict_settings")
    assert "policy overrides" in report["detail"]
