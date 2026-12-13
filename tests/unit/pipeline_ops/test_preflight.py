"""C-#16：``pipeline_ops.preflight`` 配置错误汇总 / 依赖口径 / 激进限速告警 / 估计直接单测。"""
from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.core.config import DEFAULTS, AppConfig, deep_merge
from omnicrawler.pipeline_ops.preflight import (
    _install_requirement,
    _required_dependencies,
    run_preflight,
)


def _make_config(tmp_path: Path, **overrides: object) -> AppConfig:
    workspace = tmp_path / "work"
    raw = deep_merge(DEFAULTS, {
        "project": {"name": "preflight", "workspace": str(workspace)},
        "source": {"kind": "crawl", "seeds": ["http://127.0.0.1:1/x"]},
        "crawl": {"max_pages": 2, "max_depth": 0, "same_host": True},
        "http": {"user_agent": "PreflightTest/1.0", "respect_robots": False, "delay_seconds": 1.0},
        **overrides,
    })
    return AppConfig(Path("<m>"), tmp_path, raw, workspace)


def test_install_requirement_parses_pip_hint_and_falls_back_to_label() -> None:
    assert _install_requirement("Playwright", "pip install omnicrawler-platform[browser]") == "omnicrawler-platform[browser]"
    assert _install_requirement("yaml", "") == "yaml"


def test_required_dependencies_by_source_and_pdf(tmp_path: Path) -> None:
    crawl = _make_config(tmp_path)
    labels = [label for label, _, _ in _required_dependencies(crawl)]
    assert labels == ["PyYAML"]

    browser = _make_config(tmp_path, source={"kind": "browser"})
    labels = [label for label, _, _ in _required_dependencies(browser)]
    assert "Playwright" in labels

    pdf = _make_config(tmp_path, processors={"pdf": {"enabled": True}})
    labels = [label for label, _, _ in _required_dependencies(pdf)]
    assert "pdfplumber" in labels and "openpyxl" in labels


def test_preflight_valid_config_reports_ok_with_disk_and_estimate(tmp_path: Path) -> None:
    result = run_preflight(_make_config(tmp_path))
    assert result["ok"] is True
    codes = {check["code"] for check in result["checks"]}
    assert "disk_space" in codes
    assert result["estimate"]["maximum_pages"] == 2
    assert result["estimate"]["sample_pages_recommended"] <= 3


def test_preflight_collects_config_errors_as_error_checks(tmp_path: Path) -> None:
    config = _make_config(tmp_path, source={"kind": "crawl", "seeds": []})
    result = run_preflight(config)
    assert result["ok"] is False
    assert result["errors"] >= 1
    assert any(check["code"].startswith("config_error_") and check["status"] == "error" for check in result["checks"])


def test_aggressive_rate_warning_with_patch_suggestion(tmp_path: Path) -> None:
    config = _make_config(
        tmp_path,
        crawl={"concurrency": 12},
        http={"delay_seconds": 0.1, "user_agent": "PreflightTest/1.0", "respect_robots": False},
    )
    result = run_preflight(config)
    warning = next(check for check in result["checks"] if check["code"] == "aggressive_rate")
    assert warning["status"] == "warning"
    assert warning["fix"]["patch"]["crawl.concurrency"] == 4
    assert warning["fix"]["patch"]["http.delay_seconds"] == 1.0


def test_browser_preflight_needs_matching_chromium_not_just_python(tmp_path: Path, monkeypatch) -> None:
    import importlib.util
    from types import SimpleNamespace

    original = importlib.util.find_spec
    package = tmp_path / "playwright"
    manifest = package / "driver/package/browsers.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"browsers":[{"name":"chromium","revision":"1234"}]}', encoding="utf8")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *args, **kwargs:
                        SimpleNamespace(origin=str(package / "__init__.py")) if name == "playwright"
                        else original(name, *args, **kwargs))
    root = tmp_path / "assets"
    root.mkdir()
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(root))
    cfg = _make_config(tmp_path, source={"kind": "browser", "seeds": ["http://127.0.0.1:1/x"]})

    def missing() -> str:
        report = run_preflight(cfg)
        by_code = {item["code"]: item for item in report["checks"]}
        assert by_code["dependency_Playwright"]["status"] == "ok"
        assert report["ok"] is False
        check = by_code["browser_chromium_asset"]
        assert check["status"] == "error" and check["fix"] is None
        assert "1234" in check["message"] and str(root) not in check["message"]
        return check["message"]

    assert "缺少" in missing()
    (root / "chromium-1228").mkdir()
    assert "不匹配" in missing()
    manifest.write_text("{}", encoding="utf8")
    checks = run_preflight(cfg)["checks"]
    assert any(item["code"] == "browser_chromium_asset" and item["status"] == "warning" for item in checks)


def test_chromium_preflight_does_not_gate_other_routes(tmp_path: Path, monkeypatch) -> None:
    from omnicrawler.core import capability_slots

    def unexpected():
        raise AssertionError("must not inspect the default Chromium for this task")

    monkeypatch.setattr(capability_slots, "playwright_chromium_asset", unexpected)
    for source, options in (
        ("crawl", {}),
        ("rest", {}),
        ("browser", {"channel": "chrome"}),
        ("browser", {"executable_path": "custom-engine"}),
        ("browser", {"engine": "selenium"}),
        ("browser", {"provider_id": "playwright-firefox"}),
        ("browser", {"kernel_family": "webkit"}),
    ):
        report = run_preflight(_make_config(tmp_path, source={"kind": source, "seeds": ["http://127.0.0.1:1/x"]}, browser=options))
        assert not any(row["code"] == "browser_chromium_asset" for row in report["checks"])


@pytest.mark.parametrize("options,expected,other,extra", [
    ({"engine": "selenium"}, "Selenium", "Playwright", "selenium"),
    ({"engine": "playwright", "provider_id": "selenium-firefox"}, "Selenium", "Playwright", "selenium"),
    ({"engine": "selenium", "provider_id": "playwright-webkit"}, "Playwright", "Selenium", "browser"),
    ({"engine": "selenium", "selenium_fallback_engine": "playwright"}, "Selenium", "Playwright", "selenium"),
])
@pytest.mark.parametrize("available", [False, True])
def test_preflight_requires_the_actual_driver_and_targets_its_own_extra(
    tmp_path, monkeypatch, options, expected, other, extra, available,
):
    import importlib.util
    from types import SimpleNamespace

    original = importlib.util.find_spec

    def find(name, *args, **kwargs):
        if name in {"playwright", "selenium"}:
            return SimpleNamespace() if (name == expected.lower()) == available else None
        return original(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", find)
    config = _make_config(tmp_path, source={"kind": "browser", "seeds": ["http://127.0.0.1:1/x"]}, browser=options)
    report = run_preflight(config)
    checks = {item["code"]: item for item in report["checks"]}
    check = checks[f"dependency_{expected}"]
    assert f"dependency_{other}" not in checks and "browser_chromium_asset" not in checks
    assert report["ok"] is available
    if available:
        assert check["status"] == "ok" and check["fix"] is None
    else:
        assert check["status"] == "error" and check["fix"]["action"] == "install"
        assert check["fix"]["requirement"] == f"omnicrawler-platform[{extra}]"


def test_unresolvable_browser_selection_is_not_a_playwright_install_problem(tmp_path):
    for options in ({"provider_id": "PRIVATE-INVALID"}, {"engine": "selenium", "kernel_family": "webkit"}):
        config = _make_config(tmp_path, source={"kind": "browser", "seeds": ["http://127.0.0.1:1/x"]}, browser=options)
        report = run_preflight(config)
        checks = {item["code"]: item for item in report["checks"]}
        assert not report["ok"] and checks["browser_runtime"]["status"] == "error"
        assert "PRIVATE-INVALID" not in checks["browser_runtime"]["message"]
        assert checks["browser_runtime"]["fix"] == {"action": "open_config"}
        assert "dependency_PyYAML" in checks
        assert not {"dependency_Playwright", "dependency_Selenium", "browser_chromium_asset"}.intersection(checks)
