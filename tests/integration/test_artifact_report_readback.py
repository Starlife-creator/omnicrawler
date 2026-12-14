"""The artifact report must agree with the sanitized summary, even when a source itself is corrupt."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.core.errors import ConfigParseError
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.pipeline import Pipeline, exporters
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

_REPORT = "artifact_integrity.json"
_RESULT = {"status": "matched", "scope": "report_only"}


def _task(root, *, verify=True, privacy=None):
    task = root / "task.json"
    outputs = {"xlsx": False, "csv": True, "jsonl": True, "privacy": privacy}
    if verify is not None:
        outputs["verify_artifact_report"] = verify
    task.write_text(json.dumps({
        "project": {"name": "files", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "egress": {"enabled": False},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
        "outputs": outputs,
    }), encoding="utf-8")
    (root / "input.json").write_bytes(b'[{"id":"seed"}]')
    workspace = root / "work"
    with StateStore(workspace / "state.sqlite3") as state:
        old, current, empty = (state.start_run("files", str(task)) for _ in range(3))
        artifacts = workspace / "artifacts"
        artifacts.mkdir()
        for run, keys in ((old, "A"), (current, "AB")):
            for letter in keys:
                file = artifacts / f"附件-{letter}.txt"
                file.write_bytes(letter.encode() * 15)
                req = CrawlRequest(f"https://example.invalid/source{letter}.txt", kind="asset")
                state.save_artifact(run, FetchResult(req, req.url, 200, {}, file.read_bytes(), 0), file)
                state.save_records(run, req, [ExtractedRecord(req.url, "item", {"id": letter})])
    return task, old, current, empty


def _edit(monkeypatch, change):
    real = exporters._delivery_page_bounds

    def after_report(config, *args, **kwargs):
        result = real(config, *args, **kwargs)
        path, = (config.workspace / "output").rglob(".delivery-*/" + _REPORT)
        change(path)
        return result

    monkeypatch.setattr(exporters, "_delivery_page_bounds", after_report)


def _damage(path, fault):
    raw = path.read_bytes()
    content = json.loads(raw)
    first, second = content["items"]
    if fault == "missing":
        path.unlink()
        return
    if fault == "broken":
        path.write_bytes(b'{"PRIVATE-CONTENT":\xff}')
        return
    if fault == "tail":
        path.write_bytes(raw + b"!" * 1024 * 1024)
        return
    if fault == "duplicate":
        path.write_bytes(b'{"ok":false,' + raw[1:])
        return
    if fault in {"actual_sha256", "expected_sha256", "source_url", "path"}:
        assert first[fault] != second[fault] and len(first[fault]) == len(second[fault])
        first[fault] = second[fault]
    elif fault == "order":
        content["items"].reverse()
    elif fault == "count":
        content["valid"] = 1
    elif fault == "type":
        content["ok"] = 1  # True == 1 is not sufficient.
    elif fault == "omitted":
        content["items"].pop()
    else:
        raise AssertionError(fault)
    path.write_text(json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8")
    if fault in {"actual_sha256", "expected_sha256", "source_url", "path", "order"}:
        assert path.stat().st_size == len(raw)


@pytest.mark.parametrize("route", ["direct", "receipt", "private"])
@pytest.mark.parametrize("fault", [
    "actual_sha256", "source_url", "expected_sha256", "path", "missing", "broken",
    "tail", "duplicate", "order", "count", "type", "omitted",
])
def test_manifest_mismatch_stops_delivery_before_replacement(tmp_path, monkeypatch, route, fault):
    task, old, current, _ = _task(tmp_path)
    config = load_config(task)
    with Pipeline(config) as pipeline:
        prior = pipeline._run_exports(old)
        key = f"{old}:export:default"
        previous = pipeline.state.export_commit(key)
    files = {Path(p): (Path(p).read_bytes(), Path(p).stat().st_mtime_ns) for p in prior["files"].values()}
    _edit(monkeypatch, lambda path: _damage(path, fault))
    output = config.workspace / "output"
    with pytest.raises(ValueError, match=r"artifact_integrity\.json.*未发布") as caught:
        if route == "direct":
            ApplicationService(task).export(current)
        elif route == "receipt":
            with Pipeline(config) as pipeline:
                pipeline._run_exports(current)
        else:
            destination = output / "delivery-attempts/required-standalone"
            destination.mkdir(parents=True)
            with StateStore(config.workspace / "state.sqlite3") as state:
                exporters._observed_export(config, state, current, destination=destination)
    assert "PRIVATE-CONTENT" not in str(caught.value) and str(tmp_path) not in str(caught.value)
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == pair for p, pair in files.items())
    with StateStore(config.workspace / "state.sqlite3") as state:
        assert state.export_commit(key) == previous
        if route == "receipt":
            assert state.export_receipt_status(f"{current}:export:default") == "failed"
    assert not list(output.rglob(".delivery-*"))
    assert not list(output.rglob("required-*/" + _REPORT))


@pytest.mark.parametrize("condition", ["intact", "missing", "corrupt", "empty"])
def test_report_match_never_claims_the_source_is_valid(tmp_path, condition):
    path, _, current, empty = _task(tmp_path)
    selected = empty if condition == "empty" else current
    source = tmp_path / "work/artifacts/附件-B.txt"
    if condition == "corrupt":
        source.write_bytes(b"X" * 15)
    elif condition == "missing":
        source.unlink()
    result = ApplicationService(path).export(selected)
    report = json.loads(Path(result["files"]["artifact_integrity"]).read_bytes())
    summary = json.loads(Path(result["files"]["summary"]).read_bytes())
    assert result["artifact_integrity"] == report == summary["artifact_integrity"]
    assert report["total"] == (0 if condition == "empty" else 2)
    assert report["ok"] is (condition in {"intact", "empty"})
    if condition in {"missing", "corrupt"}:
        assert report[condition] == 1 and report["valid"] == 1
    assert result["delivery"]["artifact_report_readback"] == summary["delivery"]["artifact_report_readback"] == _RESULT
    assert not validate_config(load_config(path), strict=True)[0]


@pytest.mark.parametrize("verify", [None, False])
def test_default_never_reopens_report(tmp_path, monkeypatch, verify):
    task, _, current, _ = _task(tmp_path, verify=verify)
    real = Path.open

    def guard(path, mode="r", *args, **kwargs):
        if path.name == _REPORT and path.parent.name.startswith(".delivery-"):
            assert "r" not in mode
        return real(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard)
    result = ApplicationService(task).export(current)
    assert result["artifact_integrity"]["ok"] and "artifact_report_readback" not in result["delivery"]
    if verify is None:
        assert "verify_artifact_report" not in load_config(task).section("outputs")


@pytest.mark.parametrize("options", [
    {"verify_artifact_report": "yes"}, {"verify_artifact_report": 1}, {"verify_artifact_report": None},
    {"exporter": "custom"},
])
def test_report_check_requires_local_builtin_and_boolean(tmp_path, options):
    task, *_ = _task(tmp_path)
    config = json.loads(task.read_text(encoding="utf-8"))
    config["outputs"].update(options)
    task.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ConfigParseError, match=r"outputs\.verify_artifact_report"):
        load_config(task)


@pytest.mark.parametrize("kind", ["redis", "scrapy"])
def test_report_check_rejects_nonlocal_flows(tmp_path, kind):
    task, *_ = _task(tmp_path)
    config = load_config(task)
    config.section("source")["kind"] = kind
    assert any("outputs.verify_artifact_report" in error for error in validate_config(config)[0])


def test_substituted_primary_cannot_claim_verified_report(tmp_path, monkeypatch):
    task, _, current, _ = _task(tmp_path)
    with Pipeline(load_config(task)) as pipeline:
        monkeypatch.setitem(pipeline.registry.exporters, "default", lambda *a: pytest.fail("reached replacement"))
        with pytest.raises(ValueError, match="outputs.verify_artifact_report"):
            pipeline._run_exports(current)


def test_cache_ignoring_unknown_key_is_rechecked_once(tmp_path, monkeypatch):
    from omnicrawler.pipeline import _exports

    task, _, current, _ = _task(tmp_path)
    with Pipeline(load_config(task)) as pipeline:
        with monkeypatch.context() as old:
            for module in (_exports, exporters):
                old.setattr(module, "verify_artifact_report_requested", lambda _: False)
            unchecked = pipeline._run_exports(current)
        assert "artifact_report_readback" not in unchecked["delivery"]
        staged = []
        _edit(monkeypatch, lambda p: staged.append(p.name))
        result = pipeline._run_exports(current)
        reused = pipeline._run_exports(current)
        assert reused["delivery"] == result["delivery"] and staged == [_REPORT]
        assert reused["delivery"]["artifact_report_readback"] == _RESULT


def test_privacy_is_applied_once_even_if_report_fields_are_removed(tmp_path, monkeypatch):
    from omnicrawler.quality import artifact_integrity

    policy = {"rules": [{"path": ["items"], "action": "remove"}, {"path": ["total"], "action": "remove"}]}
    task, _, current, _ = _task(tmp_path, privacy=policy)
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    config = json.loads(task.read_text(encoding="utf-8"))
    config["outputs"].update(csv=False, jsonl=False)
    task.write_text(json.dumps(config), encoding="utf-8")
    sha = artifact_integrity._sha256
    hashed = []

    def observe(path):
        hashed.append(path.name)
        return sha(path)

    monkeypatch.setattr(artifact_integrity, "_sha256", observe)
    checked = ApplicationService(task).export(current)
    assert sorted(hashed) == ["附件-A.txt", "附件-B.txt"]
    report = Path(checked["files"]["artifact_integrity"]).read_bytes()
    assert b'"items"' not in report and b'"total"' not in report and b"example.invalid" not in report
    assert checked["delivery"]["artifact_report_readback"] == _RESULT
    config["outputs"]["verify_artifact_report"] = False
    task.write_text(json.dumps(config), encoding="utf-8")
    before = ApplicationService(task).export(current)
    assert before["privacy"] == checked["privacy"] and checked["privacy"]["counts"]["field"] >= 2
    assert Path(before["files"]["artifact_integrity"]).read_bytes() == report


def test_explicit_export_without_run_compares_the_existing_inventory(tmp_path):
    task, _, _, _ = _task(tmp_path)
    result = ApplicationService(task).export()
    assert result["run_id"] is None
    # The same URL and bytes in two runs make one inventory entry.
    assert result["artifact_integrity"]["total"] == 2
    assert result["delivery"]["artifact_report_readback"] == _RESULT


def test_verifier_does_not_trust_the_writer_buffer(tmp_path, monkeypatch):
    task, old, current, _ = _task(tmp_path)
    service = ApplicationService(task)
    prior = Path(service.export(old)["files"]["artifact_integrity"])
    before = prior.read_bytes(), prior.stat().st_mtime_ns
    dumps = json.dumps

    def wrong_report(value, *a, **kw):
        if isinstance(value, dict) and "items" in value and "corrupt" in value:
            return dumps({**value, "valid": 9}, *a, **kw)
        return dumps(value, *a, **kw)

    monkeypatch.setattr(exporters.json, "dumps", wrong_report)
    with pytest.raises(ValueError, match=r"artifact_integrity\.json"):
        service.export(current)
    assert before == (prior.read_bytes(), prior.stat().st_mtime_ns)


def test_cli_and_receipt_never_echo_reader_details(tmp_path, monkeypatch, capsys, caplog):
    from omnicrawler.cli import main

    task, old, current, _ = _task(tmp_path)
    prior = ApplicationService(task).export(old)
    before = {Path(p): Path(p).read_bytes() for p in prior["files"].values()}
    original = Path.open

    def fail(path, mode="r", *a, **kw):
        if path.name == _REPORT and path.parent.name.startswith(".delivery-") and "r" in mode:
            raise RuntimeError("PRIVATE-READER-TEXT")
        return original(path, mode, *a, **kw)

    monkeypatch.setattr(Path, "open", fail)
    with pytest.raises(SystemExit) as stopped:
        main(["export", "-c", str(task), "--run-id", current, "--json"])
    out, err = capsys.readouterr()
    message = json.loads(out)["error"]
    assert stopped.value.code == 1 and message["type"] == "ValueError" and _REPORT in message["message"]
    with Pipeline(load_config(task)) as pipeline:
        with pytest.raises(ValueError, match="未发布"):
            pipeline._run_exports(current)
        failure = pipeline.state.export_commit(f"{current}:export:default")
    assert failure["status"] == "failed" and "PRIVATE-READER-TEXT" not in str(failure) + out + err + caplog.text
    assert all(p.read_bytes() == data for p, data in before.items())


def test_cancelled_report_check_never_reaches_publication(tmp_path, monkeypatch):
    task, old, _, _ = _task(tmp_path)
    config = load_config(task)
    with Pipeline(config) as pipeline:
        prior = pipeline._run_exports(old)
        before = {Path(p): Path(p).read_bytes() for p in prior["files"].values()}
        previous = pipeline.state.export_commit(f"{old}:export:default")
        original = Path.open

        def interrupt(path, mode="r", *args, **kwargs):
            if path.name == _REPORT and path.parent.name.startswith(".delivery-") and "r" in mode:
                pipeline.run_control.request_stop()
            return original(path, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", interrupt)
        monkeypatch.setattr(exporters, "_publish_delivery", lambda *a, **kw: pytest.fail("entered publication"))
        result = pipeline.run()
        assert result["status"] == "cancelled"
        assert result["export"]["delivery_outcome"] == {"status": "not_published", "reason": "cancelled"}
        assert pipeline.state.export_commit(f"{old}:export:default") == previous
        assert pipeline.state.export_receipt_status(result["run_id"] + ":export:default") != "succeeded"
        assert all(p.read_bytes() == data for p, data in before.items())
    assert not list((config.workspace / "output").rglob(".delivery-*"))


@pytest.mark.parametrize("oversized", [False, True])
def test_platform_newlines_and_bounded_read_even_with_large_suffix(tmp_path, monkeypatch, oversized):
    from contextlib import contextmanager

    task, _, current, _ = _task(tmp_path)
    ready = []
    reads = []
    original = Path.open

    def rewrite(path):
        text = path.read_text(encoding="utf-8")
        body = text.replace("\n", "\r\n").encode("utf-8")
        path.write_bytes(body + (b" " * 1024 * 1024 if oversized else b""))
        ready.append((path, len(text)))

    @contextmanager
    def bounded(handle):
        with handle:
            class Reader:
                def read(self, size):
                    reads.append(size)
                    return handle.read(size)

            yield Reader()

    def guard(path, mode="r", *args, **kwargs):
        handle = original(path, mode, *args, **kwargs)
        if ready and path == ready[0][0] and "r" in mode:
            return bounded(handle)
        return handle

    _edit(monkeypatch, rewrite)
    monkeypatch.setattr(Path, "open", guard)
    service = ApplicationService(task)
    if oversized:
        with pytest.raises(ValueError, match="未发布"):
            service.export(current)
    else:
        assert service.export(current)["delivery"]["artifact_report_readback"] == _RESULT
    expected = ready[0][1]
    assert reads and 0 < min(reads) <= max(reads) < expected and sum(reads) == expected + 1


def test_failed_same_run_refresh_keeps_old_products_and_prior_receipt(tmp_path, monkeypatch):
    task, _, current, _ = _task(tmp_path)
    with Pipeline(load_config(task)) as pipeline:
        first = pipeline._run_exports(current)
        files = {Path(p): (Path(p).read_bytes(), Path(p).stat().st_mtime_ns) for p in first["files"].values()}
        key = current + ":export:default"
        result = pipeline.state.export_commit(key)["result"]
        with monkeypatch.context() as fault:
            _edit(fault, lambda p: _damage(p, "source_url"))
            with pytest.raises(ValueError, match="未发布"):
                pipeline._run_exports(current, force=True)
        failure = pipeline.state.export_commit(key)
        assert failure["status"] == "failed" and failure["previous_success"] == result
        assert all((p.read_bytes(), p.stat().st_mtime_ns) == pair for p, pair in files.items())
        assert pipeline._run_exports(current)["delivery"]["artifact_report_readback"] == _RESULT
        assert pipeline.state.export_receipt_status(key) == "succeeded"
