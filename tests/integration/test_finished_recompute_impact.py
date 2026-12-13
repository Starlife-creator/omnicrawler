from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.getting_started import create_starter


def test_closed_run_changes_choose_different_recompute_start_points(tmp_path: Path, capsys):
    from omnicrawler.services.run_revision_preview import preview_finished_impact

    path = create_starter(tmp_path)
    run = ApplicationService(path).run()["run_id"]
    base = load_config(path)

    def proposed(name, section, attr, value):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data[section][attr] = value
        config_path = path.parent / f"{name}.yaml"
        config_path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return load_config(config_path)

    changed_formats = proposed("format", "outputs", "xlsx", False)
    main(["plan", "-c", str(path), "--impact-run", run, "--compare", str(changed_formats.path)])
    report = json.loads(capsys.readouterr().out)
    assert report["start_from"] == "delivery"
    assert report["applied"] is False and report["network_requests"] == 0

    raw_fields = yaml.safe_load(path.read_text(encoding="utf-8"))["extract"]["fields"]
    raw_fields["price"] = {"path": "cost"}
    report = preview_finished_impact(base, proposed("field", "extract", "fields", raw_fields), run)
    assert report["start_from"] == "verify_source_before_projection"
    assert report["source_scope"] == {"distinct_seen": 1, "records_seen": 3, "scan_truncated": False}
    assert report["reuse_verified"] is False

    report = preview_finished_impact(base, proposed("scope", "crawl", "max_pages", 2), run)
    assert report["start_from"] == "review_full_scope"
    with pytest.raises(ValueError, match="原任务不匹配"):
        preview_finished_impact(changed_formats, base, run)
