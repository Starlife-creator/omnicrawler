from __future__ import annotations

import pytest

from omnicrawler.core.config import DEFAULTS, AppConfig, validate_config
from omnicrawler.core.models import CrawlRequest
from omnicrawler.services.record_sinks import RecordSinkManager, build_record_sink_manager


class _FailingSink:
    def write(self, *_args) -> int:
        raise RuntimeError("temporarily unavailable")

    def close(self) -> None:
        raise RuntimeError("still unavailable")


def test_sink_errors_are_bounded_but_counts_remain_complete() -> None:
    manager = RecordSinkManager(sinks=[("mirror", _FailingSink())], max_errors=2, fail_open=True)
    request = CrawlRequest("https://example.com")
    for _ in range(3):
        manager.write("run", request, [])
    manager.close()

    status = manager.status()
    assert status["error_counts"] == {"mirror": 4}
    assert len(status["recent_errors"]) == 2
    assert {item["sink"] for item in status["recent_errors"]} == {"mirror"}


def test_s2516_default_fail_closed_raises_on_sink_error() -> None:
    manager = RecordSinkManager(sinks=[("mirror", _FailingSink())], max_errors=2)
    request = CrawlRequest("https://example.com")
    with pytest.raises(RuntimeError, match="unavailable"):
        manager.write("run", request, [])
    with pytest.raises(RuntimeError, match="unavailable"):
        manager.close()


def test_s2516_default_config_is_fail_closed(tmp_path) -> None:
    config = AppConfig(
        tmp_path / "task.yaml", tmp_path,
        {
            **DEFAULTS,
            "project": {"name": "test", "workspace": str(tmp_path / "work")},
            "source": {"kind": "static_html", "seeds": ["https://example.com/"]},
        },
        tmp_path / "work",
    )
    manager = build_record_sink_manager(config)
    assert manager.fail_open is False


def test_negative_storage_error_limit_is_rejected(tmp_path) -> None:
    config = AppConfig(
        tmp_path / "task.yaml", tmp_path,
        {
            **DEFAULTS,
            "project": {"name": "test", "workspace": str(tmp_path / "work")},
            "storage": {"records": {"backends": [], "max_errors": -1}},
        },
        tmp_path / "work",
    )
    with pytest.raises(ValueError, match="max_errors"):
        build_record_sink_manager(config)



@pytest.mark.parametrize("setting", [None, False, True, "true", 1])
def test_pdf_mirror_requires_a_boolean_opt_in(tmp_path, setting) -> None:
    assert DEFAULTS["storage"]["records"]["include_pdf_projections"] is False
    records = {} if setting is None else {"include_pdf_projections": setting}
    config = AppConfig(
        tmp_path / "task.yaml", tmp_path,
        {
            **DEFAULTS,
            "project": {"name": "test", "workspace": str(tmp_path / "work")},
            "source": {"kind": "static_html", "seeds": ["https://example.com/"]},
            "storage": {"records": records},
        },
        tmp_path / "work",
    )
    errors, _ = validate_config(config)
    assert any("storage.records.include_pdf_projections" in error for error in errors) == (
        setting is not None and not isinstance(setting, bool)
    )
