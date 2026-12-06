import json

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.pipeline import Pipeline
from omnicrawler.services.reprocess_review import ReprocessReview


def config(tmp_path):
    path = tmp_path / "task.yaml"
    path.write_text("project: {name: safe-reprocess, workspace: work}\nsource: {kind: static_html, seeds: [https://example.org/]}\nextract: {mode: html, enrich: false, fields: {amount: {selector: b, type: number, required: true, critical: true}}}\n", encoding="utf-8")
    return load_config(path)


def test_corrupt_archive_is_rejected_before_existing_record_reset(tmp_path):
    with Pipeline(config(tmp_path)) as pipeline:
        run = pipeline.state.start_run("safe", "task.yaml")
        request = CrawlRequest("https://example.org/")
        raw = pipeline.workspace / "raw" / "page.html"
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_bytes(b"original archive")
        pipeline.state.save_response(run, FetchResult(request, request.url, 200, {}, raw.read_bytes(), 0), str(raw))
        pipeline.state.save_records(run, request, [ExtractedRecord(request.url, "item", {"amount": 100})])
        raw.write_bytes(b"modified archive")
        with pytest.raises(RuntimeError, match="hash mismatch"):
            pipeline.reprocess_records(run)
        assert json.loads(pipeline.state.rows("SELECT data_json FROM records")[0]["data_json"]) == {"amount": 100}
        assert not pipeline.state.rows("SELECT * FROM audit_events WHERE action='reprocess_records_started'")


@pytest.mark.parametrize("conditional", [False, True], ids=["changed-200", "changed-200-then-304"])
def test_changed_unarchived_source_cannot_roll_back_delivery(tmp_path, conditional):
    with Pipeline(config(tmp_path)) as pipeline:
        run = pipeline.state.start_run("safe", "task.yaml")
        request = CrawlRequest("https://example.org/")
        archive = pipeline.workspace / "old.html"
        archive.write_bytes(b"<b>11</b>")
        headers = {"content-type": "text/html"}
        pipeline.state.save_response(run, FetchResult(request, request.url, 200, headers, archive.read_bytes(), 0), str(archive))
        pipeline.state.save_response(run, FetchResult(request, request.url, 200, headers, b"<b>22</b>", 0), None)
        if conditional:
            pipeline.state.save_response(run, FetchResult(request, request.url, 304, {}, b"", 0), None)
        pipeline.state.save_records(run, request, [ExtractedRecord(request.url, "item", {"amount": "22"})])
        pipeline._run_exports(run, force=True)
        csv_path = pipeline.workspace / "output" / "records.csv"
        previous_csv = csv_path.read_bytes()
        previous_records = pipeline.state.rows("SELECT * FROM records")

        with pytest.raises(ValueError, match="Latest source version has no matching archive"):
            pipeline.reprocess_records(run, record_id=previous_records[0]["record_id"])
        with pytest.raises(RuntimeError, match="matching archive for the latest source version"):
            pipeline.reprocess_records(run)
        assert pipeline.state.rows("SELECT * FROM records") == previous_records
        assert csv_path.read_bytes() == previous_csv
        assert not pipeline.state.rows("SELECT 1 FROM audit_events WHERE action='reprocess_records_started'")


@pytest.mark.parametrize("conditional", [False, True], ids=["matching-200", "matching-304"])
def test_batch_replays_only_the_latest_confirmed_body(tmp_path, conditional):
    with Pipeline(config(tmp_path)) as pipeline:
        run = pipeline.state.start_run("safe", "task.yaml")
        request = CrawlRequest("https://example.org/")
        headers = {"content-type": "text/html"}
        for version in (11, 22):
            archive = pipeline.workspace / f"{version}.html"
            body = f"<b>{version}</b>".encode()
            archive.write_bytes(body)
            pipeline.state.save_response(run, FetchResult(request, request.url, 200, headers, body, 0), str(archive))
        if conditional:
            result = FetchResult(request, request.url, 304, {}, b"", 0)
        else:
            result = FetchResult(request, request.url, 200, headers, b"<b>22</b>", 0)
        pipeline.state.save_response(run, result, None)
        summary = pipeline.reprocess_records(run)
        assert summary["status"] == "succeeded" and summary["export_refreshed"]
        assert summary["reprocessed_responses"] == 1
        records = pipeline.state.rows("SELECT data_json FROM records")
        assert [json.loads(row["data_json"])["amount"] for row in records] == ["22"]


def test_batch_reprocess_keeps_previous_delivery_until_every_source_succeeds(tmp_path, monkeypatch):
    with Pipeline(config(tmp_path)) as pipeline:
        run = pipeline.state.start_run("safe", "task.yaml")
        raw_dir = pipeline.workspace / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        for index in (1, 2):
            request = CrawlRequest(f"https://example.org/{index}")
            raw = raw_dir / f"{index}.html"
            body = f"<b>{index * 11}</b>".encode()
            raw.write_bytes(body)
            response = FetchResult(request, request.url, 200, {"content-type": "text/html"}, body, 0)
            pipeline.state.save_response(run, response, str(raw))
            pipeline.state.save_records(run, request, [ExtractedRecord(request.url, "item", {"amount": index * 100})])
        edited = pipeline.state.rows("SELECT record_id FROM records WHERE source_url LIKE '%/2'")[0]["record_id"]
        pipeline.state.edit_record(edited, "amount", 222)
        pipeline._run_exports(run, force=True)
        csv_path = pipeline.workspace / "output" / "records.csv"
        previous_csv = csv_path.read_bytes()
        previous_records = pipeline.state.rows("SELECT * FROM records ORDER BY source_url")
        previous_quality = pipeline.state.quality_stats(run)
        handle_result = pipeline._handle_result

        def fail_on_second_source(run_id, result, depth, **kwargs):
            if result.final_url.endswith("/2"):
                raise RuntimeError("second source could not be extracted")
            return handle_result(run_id, result, depth, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(pipeline, "_handle_result", fail_on_second_source)
            failed = pipeline.reprocess_records(run)
        assert failed["status"] == "failed"
        assert failed["failures"] == 1 and failed["reprocessed_responses"] == 1
        assert not failed["export_refreshed"]
        assert pipeline.state.rows("SELECT * FROM records ORDER BY source_url") == previous_records
        assert pipeline.state.quality_stats(run) == previous_quality
        assert csv_path.read_bytes() == previous_csv
        assert pipeline.state.rows("SELECT * FROM errors WHERE stage='reprocess'")

        succeeded = pipeline.reprocess_records(run)
        assert succeeded["status"] == "succeeded" and succeeded["export_refreshed"]
        recovered = pipeline.state.rows("SELECT data_json FROM records ORDER BY source_url")
        assert [json.loads(row["data_json"])["amount"] for row in recovered] == ["11", 222]
        assert csv_path.read_bytes() != previous_csv


def test_review_candidate_has_contract_quality_and_acceptance_cannot_hide_it(tmp_path):
    with Pipeline(config(tmp_path)) as pipeline:
        run = pipeline.state.start_run("safe", "task.yaml")
        request = CrawlRequest("https://example.org/")
        pipeline.state.save_records(run, request, [ExtractedRecord(request.url, "item", {"amount": 100})])
        record_id = pipeline.state.rows("SELECT record_id FROM records")[0]["record_id"]
        pipeline.state.edit_record(record_id, "amount", 101)
        pipeline._handle_result(run, FetchResult(request, request.url, 200, {"content-type": "text/html"}, b"<b>not a number</b>", 0), 0, discover=False)
        service = ReprocessReview(pipeline.state)
        snapshot = service.load(record_id)
        quality = snapshot["candidate"]["records"][0]["evidence"]["_quality"]
        assert quality["review_required"] and quality["validation_errors"]
        assert not pipeline.state.quality_stats(run)
        updated = service.resolve(record_id, snapshot["token"], candidate_index=0, reason="Mapping confirmed; value still requires correction")
        assert updated["evidence"]["_quality"]["review_required"]
        assert pipeline.state.review_queue(run)

def test_euc_jp_archive_replays_with_original_charset(tmp_path):
    path = tmp_path / "labels.yaml"
    path.write_text(
        "project: {name: encoded-archive, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org/]}\n"
        "extract: {mode: html, enrich: false, fields: {label: {selector: b}}}\n",
        encoding="utf-8",
    )
    expected = "売上：東京都"
    with Pipeline(load_config(path)) as pipeline:
        run = pipeline.state.start_run("labels", str(path))
        request = CrawlRequest("https://example.org/")
        archive = pipeline.workspace / "source.html"
        archive.parent.mkdir(parents=True, exist_ok=True)
        raw = f"<b>{expected}</b>".encode("euc-jp")
        archive.write_bytes(raw)
        pipeline.state.save_response(
            run, FetchResult(request, request.url, 200, {"content-type": "text/html; charset=euc-jp"}, raw, 0),
            str(archive),
        )
        pipeline.state.save_records(run, request, [ExtractedRecord(request.url, "item", {"label": "before"})])
        summary = pipeline.reprocess_records(run)
        assert summary["status"] == "succeeded", summary
        row = pipeline.state.rows("SELECT data_json FROM records WHERE run_id=?", (run,))[0]
        assert json.loads(row["data_json"])["label"] == expected
