import json

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest
from omnicrawler.pipeline import Pipeline
from omnicrawler.pipeline_ops.preflight import run_sample
from omnicrawler.services.getting_started import create_starter, progress
from omnicrawler.sources.local_files import fetch, seed
from tests.unit.env_markers import requires_writable_data_dir


def test_fresh_starters_preserve_previous_edits_and_need_no_network(tmp_path):
    first = create_starter(tmp_path)
    first.write_bytes(first.read_bytes() + b"# user edit\n")
    before = first.read_bytes()
    second = create_starter(tmp_path)
    assert first != second and first.read_bytes() == before
    config = load_config(second)
    assert config.source_kind == "file" and config.section("ai")["mode"] == "disabled"
    with Pipeline(config) as pipeline:
        summary = pipeline.run()
    assert summary["status"] == "succeeded" and summary["records"] == 3
    records = [json.loads(line)["data"] for line in (config.workspace / "output/records.jsonl").read_text(encoding="utf8").splitlines()]
    zero = next(row for row in records if row["name"] == "苹果")
    assert type(zero["price"]) is int and zero["price"] == 0 and zero["in_stock"] is False


@requires_writable_data_dir
def test_progress_is_bound_to_current_trial_and_run_and_keeps_review_pending(tmp_path):
    path = create_starter(tmp_path)
    config = load_config(path)
    assert progress(config)["next_step"]["step"] == "trial"
    result = run_sample(config, pages=1)
    assert result["sample"]["status"] == "succeeded"
    assert progress(config)["next_step"]["step"] == "run"
    with Pipeline(config) as pipeline:
        assert pipeline.run()["status"] == "succeeded"
    current = progress(config)
    assert current["next_step"]["step"] == "delivery"
    assert current["next_step"]["state"] == "awaiting_user_review"
    config.raw["extract"]["fields"]["price"]["path"] = "different_price"
    changed = progress(config)
    assert changed["next_step"]["step"] == "trial" and changed["next_step"]["state"] == "stale"


def test_declared_json_object_list_goes_directly_to_trial_then_real_review(tmp_path):
    config = load_config(create_starter(tmp_path))
    extract = config.section("extract")
    extract.update(fields={}, processor_options={"collection_contract": {"object_array": True}})
    assert progress(config)["next_step"]["step"] == "trial"
    trial = run_sample(config, pages=1)
    assert trial["ok"] and trial["sample"]["records"] == 3
    assert progress(config)["next_step"]["step"] == "run"
    with Pipeline(config) as pipeline:
        assert pipeline.run()["status"] == "succeeded"
    rows = [json.loads(line)["data"] for line in
            (config.workspace / "output/records.jsonl").read_text(encoding="utf8").splitlines()]
    assert rows == json.loads((config.path.parent / "items.json").read_text(encoding="utf8"))["items"]
    current = progress(config)
    assert current["next_step"]["step"] == "delivery"
    assert current["next_step"]["state"] == "awaiting_user_review"
    config.raw["task"] = {"requested_fields": ["unknown"]}
    assert progress(config)["next_step"]["step"] == "fields"
    config.raw.pop("task")
    extract.pop("processor_options")
    assert progress(config)["next_step"]["step"] == "fields"


def test_local_import_does_not_allow_undeclared_or_escaping_files(tmp_path):
    config = load_config(create_starter(tmp_path))
    unrelated = config.path.parent / "private.json"
    unrelated.write_text('{"private":true}', encoding="utf8")
    with pytest.raises(PermissionError, match="明确列出"):
        fetch(config, CrawlRequest(unrelated.as_uri()))
    config.raw["source"]["local_files"] = ["../outside.json"]
    with pytest.raises(PermissionError, match="不能越过"):
        seed(config)


def test_local_import_blocks_links_and_oversized_inputs(tmp_path):
    config = load_config(create_starter(tmp_path))
    data = config.path.parent / "items.json"
    with data.open("wb") as stream:
        stream.truncate(16 * 1024 * 1024 + 1)
    with pytest.raises(ValueError, match="16 MiB"):
        fetch(config, CrawlRequest(data.as_uri()))


def test_network_policy_still_rejects_file_urls(tmp_path):
    from omnicrawler.core.errors import PolicyBlockedError
    from omnicrawler.security.policy import NetworkTargetPolicy
    config = load_config(create_starter(tmp_path))
    with pytest.raises(PolicyBlockedError):
        NetworkTargetPolicy(config).require(config.section("source")["seeds"][0])


def test_guidance_reads_its_own_sealed_data_without_calling_it_correct(tmp_path):
    config = load_config(create_starter(tmp_path))
    run_sample(config, pages=1)
    with Pipeline(config) as pipeline:
        assert pipeline.run()["status"] == "succeeded"
    output = config.workspace / "output/records.jsonl"
    original = output.read_bytes()

    observed = progress(config)
    assert observed["delivery_readback"] == {
        "state": "verified", "format": "jsonl", "records": 3, "semantic_review": "not_performed",
    }
    assert observed["next_step"]["state"] == "awaiting_user_review"
    assert output.read_bytes() == original

    output.write_bytes(original.replace(b'"price": 0', b'"price": 9', 1))
    assert output.read_bytes() != original
    observed = progress(config)
    assert observed["delivery_readback"]["state"] == "missing_or_changed"
    assert observed["next_step"]["state"] == "repair_delivery"
    output.unlink()
    assert progress(config)["delivery_readback"]["state"] == "missing_or_changed"


def test_delivery_correction_links_distinct_rows_and_clears_only_after_reexport(tmp_path):
    config = load_config(create_starter(tmp_path))
    run_sample(config, pages=1)
    with Pipeline(config) as pipeline:
        run = pipeline.run()["run_id"]
        output = config.workspace / "output/records.jsonl"
        original = output.read_bytes()
        ids = [json.loads(line)["record_id"] for line in original.splitlines()]
        assert progress(config)["delivery_readback"]["state"] == "verified"
        pipeline.state.edit_record(ids[0], "private-field-name", "private-replacement", reason="private-note")
        pipeline.state.edit_record(ids[0], "price", 0)
        pipeline.state.edit_record(ids[1], "in_stock", False)
        after = progress(config)
        check = after["delivery_readback"]
        assert check["state"] == "edited_after_export" and check["file_receipt"] == "verified"
        assert check["possibly_affected_records"] == 2 and check["semantic_review"] == "not_performed"
        assert after["next_step"]["state"] == "repair_delivery" and "更正" in after["next_step"]["action"]
        assert progress(config)["delivery_readback"] == check and output.read_bytes() == original
        assert not any(value in json.dumps(after) for value in (*ids, "private-field-name", "private-replacement", "private-note"))
        pipeline._run_exports(run, force=True)
        assert output.read_bytes() != original
        current = progress(config)
        assert current["delivery_readback"]["state"] == "verified"
        assert current["next_step"]["state"] == "awaiting_user_review"


def test_delivery_correction_does_not_cross_runs_or_mask_changed_files(tmp_path):
    from omnicrawler.core.models import ExtractedRecord
    from omnicrawler.services.getting_started import _readback

    config = load_config(create_starter(tmp_path))
    with Pipeline(config) as pipeline:
        run = pipeline.run()["run_id"]
        output = config.workspace / "output/records.jsonl"
        original = output.read_bytes()
        first = json.loads(original.splitlines()[0])["record_id"]
        other = pipeline.state.start_run("other", str(config.path))
        url = (config.path.parent / "items.json").as_uri()
        pipeline.state.save_records(other, CrawlRequest(url), [ExtractedRecord(url, "item", {"price": 0})])
        record = pipeline.state.rows("SELECT record_id FROM records WHERE run_id=?", (other,))[0]["record_id"]
        pipeline.state.edit_record(record, "price", 10)
        pipeline.state.finish_run(other, "succeeded", {})
        assert _readback(config, run)["state"] == "verified"
        pipeline.state.edit_record(first, "price", 22)
        assert _readback(config, run)["possibly_affected_records"] == 1
        output.write_bytes(original + b"\n")
        assert _readback(config, run)["state"] == "missing_or_changed"


@pytest.mark.parametrize("kind", ["tie", "unknown", "too_many"])
def test_delivery_correction_without_clear_order_is_not_a_claim(tmp_path, monkeypatch, kind):
    from omnicrawler.services import getting_started

    config = load_config(create_starter(tmp_path))
    with Pipeline(config) as pipeline:
        run = pipeline.run()["run_id"]
        output = config.workspace / "output/records.jsonl"
        original = output.read_bytes()
        first = json.loads(original.splitlines()[0])["record_id"]
        pipeline.state.edit_record(first, "price", 13)
        if kind == "too_many":
            monkeypatch.setattr(getting_started, "_MAX_CORRECTIONS", 1)
            pipeline.state.edit_record(first, "price", 14)
        else:
            conn = pipeline.state.conn
            stamp = conn.execute("SELECT updated_at FROM stage_checkpoints WHERE run_id=? AND stage='export_input'",
                                 (run,)).fetchone()[0]
            with conn:
                conn.execute("UPDATE record_edits SET created_at=? WHERE record_id=?",
                             (stamp if kind == "tie" else "unknown", first))
        report = progress(config)
        check = report["delivery_readback"]
        assert check["state"] == "correction_impact_unknown" and check["file_receipt"] == "verified"
        assert "possibly_affected_records" not in check
        assert report["steps"][-1]["state"] == "repair_delivery"
        assert output.read_bytes() == original
