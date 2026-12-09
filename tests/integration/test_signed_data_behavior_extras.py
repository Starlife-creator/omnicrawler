"""P10: fixed published packages, stock worker and synthetic records only."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.pipeline.core import Pipeline
from omnicrawler.plugins.plugin_subprocess_adapter import SubprocessTransformerAdapter
from omnicrawler.services.application_service import ApplicationService

from .test_signed_declared_hook_behavior import _selected


def _task(root, settings, **options):
    path = root / "task.json"
    config = {
        "project": {"name": "published-data-behavior", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["example.json"]},
        "plugins": settings, "egress": {"enabled": False},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
        **options,
    }
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def test_signed_mask_full_redaction_in_published_processor_and_transformer(tmp_path):
    plugin = "mask-sensitive"
    settings = _selected(tmp_path, plugin, "1.2.2", set())
    opts = {"engine": "standalone", "keep": 0}
    task = _task(tmp_path, settings, extract={"mode": plugin, "enrich": False, "processor_options": opts})
    # Reserved domain and an explicitly synthetic business identifier, not user information.
    sample = "mask-fixture@example.invalid"
    plain = {"email": sample, "order_id": "QA-00017", "description": "plain fixture"}
    (tmp_path / "example.json").write_text(json.dumps([plain]), encoding="utf-8")
    result = ApplicationService(task).run()
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", 1, 0)
    destination = Path(result["export"]["files"]["jsonl"])
    payload = destination.read_bytes()
    (row,) = [json.loads(line) for line in payload.splitlines()]
    expected = {**plain, "email": "*" * len(sample)}
    assert row["data"] == expected and sample.encode() not in payload
    cfg = load_config(task)
    with Pipeline(cfg) as pipeline:
        factory = pipeline.registry.transformers[plugin]
        transformer = factory(cfg, opts)
        assert isinstance(transformer, SubprocessTransformerAdapter)
        record = ExtractedRecord("urn:example:row", "fixture", plain, {"email": sample, "tag": "fixture"})
        converted = transformer.transform(record)
        assert isinstance(converted, ExtractedRecord)
        assert converted.data == expected and converted.evidence == {"email": "*" * len(sample), "tag": "fixture"}
        # Invalid keep is a configuration error, not a silent fallback to exposing more text.
        with pytest.raises((RuntimeError, ValueError), match="keep"):
            factory(cfg, {"engine": "standalone", "keep": -1}).transform(record)
    assert destination.read_bytes() == payload


def test_signed_export_jsonl_rejects_nonfinite_data_without_publishing_new_artifact(tmp_path):
    plugin = "export-jsonl"
    settings = _selected(tmp_path, plugin, "1.2.0", {"records:read", "artifacts:write"})
    target = "published-fidelity.jsonl"
    task = _task(tmp_path, settings, outputs={"exporter": plugin, "exporter_options": {plugin: {"name": target}}})
    source = tmp_path / "example.json"
    source.write_text("[]", encoding="utf-8")
    request = CrawlRequest(source.resolve().as_uri())
    cfg = load_config(task)
    def record(data):
        return ExtractedRecord(request.url, "strict_json", data, {})
    with Pipeline(cfg) as p:
        first = p.state.start_run("complete", str(task))
        control = {"number": 1.25, "literal": "Infinity", "zero": 0, "flag": False}
        assert p.state.save_records(first, request, [record(control)]) == 1
        bad = p.state.start_run("legacy", str(task))
        for value in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(ValueError):
                p.state.save_records(bad, request, [record({"number": value})])
        assert not p.state.rows("SELECT 1 FROM records WHERE run_id=?", (bad,))
        # A legal JSON exponent in an imported/older database can overflow when read as a Python float.
        # The ordinary writer above rejects all three nonfinite values. This setup tests the delivery
        # boundary too; it does not assert that a broker-rejected float reached the plugin's serializer.
        assert p.state.save_records(bad, request, [record({"number": 1})]) == 1
        with p.state.conn:
            p.state.conn.execute("UPDATE records SET data_json=? WHERE run_id=?", ('{"number":1e999}', bad))

    app = ApplicationService(task)
    delivered = app.export(first)
    output = cfg.workspace / "output"
    (artifact,) = output.rglob(target)
    good = artifact.read_bytes()
    assert hashlib.sha256(good).hexdigest() == delivered["artifact"]["sha256"]
    assert delivered["count"] == 1 and [json.loads(line) for line in good.splitlines()] == [control]
    with pytest.raises((ValueError, RuntimeError, ArithmeticError)):
        app.export(bad)
    with Pipeline(cfg) as p:
        receipt = p.state.export_commit(f"{bad}:export:{plugin}")
        assert receipt and receipt["status"] == "failed"
    assert list(output.rglob(target)) == [artifact] and artifact.read_bytes() == good
