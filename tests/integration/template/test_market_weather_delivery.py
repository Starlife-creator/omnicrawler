"""Verify that the signed market weather template runs through the host."""

import json
from pathlib import Path

import pytest
import yaml

from omnicrawler.plugins.market_client import download_and_verify, download_template_and_verify
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.templates.template_catalog import TemplateCatalog


def test_signed_weather_template_loads_its_processor_and_delivers_rows(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[3]
    market = repo.parent / "OmniCrawler-market"
    if not (market / "catalog.json").is_file():
        pytest.skip("requires the sibling market checkout")
    trust = str(repo / "configs" / "plugin_trust.pub.pem")
    plugin = "hourly-weather-rows"
    template = "environment/market/openmeteo-weather"
    templates = tmp_path / "templates"
    download_and_verify(plugin, str(market), tmp_path / "plugins_installed", trust)
    download_template_and_verify(template, str(market), templates, trust)
    config = TemplateCatalog(templates).render(template, {"latitude": "0", "longitude": "0"})
    config["project"].update(root=".", workspace="work")
    config["source"] = {"kind": "file", "local_files": ["weather.json"]}
    config["outputs"] = {"jsonl": True, "csv": False, "xlsx": False}
    config["plugins"] = {
        "trust_public_key": trust, "paths": [f"plugins_installed/{plugin}"],
        "enabled_market_plugins": [plugin], "allow_degraded_sandbox": True,
    }
    units = {"time": "iso8601", "temperature_2m": "°C", "precipitation": "mm", "wind_speed_10m": "km/h"}
    sample = {"latitude": 0, "longitude": 0, "timezone": "UTC", "hourly_units": units,
              "hourly": {"time": ["2026-12-07T00:00", "2026-12-07T01:00"], "temperature_2m": [0, None],
                         "precipitation": [None, 0], "wind_speed_10m": [1, 2]}}
    (tmp_path / "weather.json").write_text(json.dumps(sample), encoding="utf-8")
    task = tmp_path / "task.yaml"
    task.write_text(yaml.safe_dump(config), encoding="utf-8")

    result = ApplicationService(task).run()
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", 2, 0)
    export = Path(result["export"]["files"]["jsonl"])
    rows = [json.loads(line)["data"] for line in export.read_text(encoding="utf-8").splitlines()]
    assert [(row["temperature_2m"], row["precipitation"]) for row in rows] == [(0, None), (None, 0)]
    assert all(row["timezone"] == "UTC" and row["units"] == units for row in rows)
