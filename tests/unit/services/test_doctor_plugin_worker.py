"""doctor reports an OS prerequisite, not execution or trust of a plugin."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import AppConfig, load_config
from omnicrawler.plugins import plugin_os_sandbox
from omnicrawler.services.doctor import _plugin_worker_preflight, run_doctor


def _config(tmp_path: Path, plugins=None, outputs=None, source_kind="static_html") -> AppConfig:
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump({
        "project": {"root": ".", "name": "preflight", "workspace": "work"},
        "source": {"kind": source_kind, "seeds": ["https://example.invalid/"]},
        "plugins": plugins or {},
        "outputs": outputs or {},
    }), encoding="utf-8")
    return load_config(path)


@pytest.fixture(autouse=True)
def _strict_environment(monkeypatch):
    monkeypatch.delenv("OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN", raising=False)


@pytest.fixture
def windows_exports(monkeypatch):
    monkeypatch.setattr(plugin_os_sandbox, "probe_os_sandbox", lambda: plugin_os_sandbox.SandboxProbe(
        available=True, backend="appcontainer", detail="synthetic system-API probe",
    ))


def test_plain_task_does_not_probe_or_require_worker(tmp_path, monkeypatch):
    def no_probe():
        pytest.fail("plain built-in task should not trigger a plugin isolation check")

    monkeypatch.setattr(plugin_os_sandbox, "probe_os_sandbox", no_probe)
    result = _plugin_worker_preflight(_config(tmp_path, {"runtime_backend": "force_subprocess"}))
    assert result["status"] == "no_explicit_request"
    assert result["references"] == []
    assert result["worker_executed"] is False


def test_required_forced_export_propagates_to_doctor_exit_status(tmp_path, windows_exports):
    config = _config(tmp_path, {"runtime_backend": "force_subprocess"}, {"exporter": "fixture-export"})
    report = run_doctor(config, probe_ai=False)
    check = report["plugin_worker"]
    assert check["status"] == "blocked" and check["required_references"] == ["fixture-export"]
    assert check["backend_probe_positive"] is True and check["configured_os_mode"] == "refuse"
    assert check["worker_executed"] is False and not report["ok"]
    assert check["error"] in report["errors"]
    assert "AppContainer" in check["error"] and "E_UNSUPPORTED_ENV" in check["error"]
    assert "allow_degraded_sandbox" not in check["error"] and "sandbox_escape" not in check["error"]


@pytest.mark.parametrize(("plugins", "outputs", "required"), [
    ({}, {"exporter": "fixture-export"}, ["fixture-export"]),  # auto route not yet established
    ({"enabled_market_plugins": ["fixture-view"], "runtime_backend": "force_subprocess"}, {}, []),
    ({"runtime_backend": "force_subprocess"},
     {"plugin_exporters": ["fixture-export"], "optional_plugin_exporters": ["fixture-export"]}, []),
    ({"runtime_backend": "force_subprocess", "fail_open": True}, {"plugin_exporters": ["fixture-export"]}, []),
])
def test_possible_or_optional_worker_is_advisory(tmp_path, windows_exports, plugins, outputs, required):
    report = run_doctor(_config(tmp_path, plugins, outputs), probe_ai=False)
    check = report["plugin_worker"]
    assert check["status"] == "conditional" and check["required_references"] == required
    assert "warning" in check and check["warning"] in report["warnings"]
    assert not any("E_UNSUPPORTED_ENV" in error for error in report["errors"])


def test_supported_prerequisite_does_not_claim_plugin_ran(tmp_path, monkeypatch):
    monkeypatch.setattr(plugin_os_sandbox, "probe_os_sandbox", lambda: plugin_os_sandbox.SandboxProbe(
        available=True, backend="landlock", detail="synthetic OS capability",
    ))
    check = _plugin_worker_preflight(_config(tmp_path, {"runtime_backend": "force_subprocess"},
                                             source_kind="fixture-source"))
    assert check["status"] == "os_preflight_passed"
    assert check["detected_backend"] == "landlock"
    assert check["required_references"] == ["fixture-source"]
    assert check["worker_executed"] is False and "warning" not in check and "error" not in check


def test_invalid_explicit_selection_is_reported_not_raised(tmp_path):
    config = _config(tmp_path, {"runtime_backend": "invalid"}, {"exporter": "fixture-export"})
    check = _plugin_worker_preflight(config)
    assert check["status"] == "invalid_configuration" and "runtime_backend" in check["error"]
