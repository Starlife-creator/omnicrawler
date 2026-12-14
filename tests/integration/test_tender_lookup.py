"""Synthetic, authorized archive projections; never fetch or publish anything."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.core.models import CrawlRequest

from .test_dila_tender_review import _BASE, _DAILY, _IDS, _NOTE, _PROC, _daily_xml, _whole_xml, _xml


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("offline lookup tried to access the network")

    monkeypatch.setattr("socket.socket.connect", unexpected)
    monkeypatch.setattr("socket.getaddrinfo", unexpected)


def _receipt(root: Path, i: int, text: str | None = None, url: str | None = None):
    raw = root / "raw"
    raw.mkdir(exist_ok=True)
    url = url or f"{_BASE}0{i+1}/31-10{i+1}.xml"
    data = (text or _xml(i)).encode()
    sha = hashlib.sha256(data).hexdigest()
    fingerprint = CrawlRequest(url).fingerprint
    (raw / f"{fingerprint}_{sha[:12]}.xml").write_bytes(data)
    return {"url": url, "final_url": url, "status_code": 200, "content_type": "text/xml",
            "size_bytes": len(data), "content_sha256": sha, "request_fingerprint": fingerprint}


def _command(root, rows, *, complete=True, original="31-101", lot="LOT-0002"):
    path = root / "index.json"
    raw = json.dumps({"version": 1, "complete": complete, "receipts": rows}, indent=2).encode()
    path.write_bytes(raw)
    return ["delivery", "tender-lookup", str(path), "--original", original, "--lot", lot,
            "--index-sha256", hashlib.sha256(raw).hexdigest()]


def _invoke(cmd, capsys):
    main(cmd)
    capture = capsys.readouterr()
    assert not capture.err
    return json.loads(capture.out)


def _snapshot(root):
    return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in root.rglob("*") if p.is_file()}


def test_lookup_uses_original_and_lot_not_explicit_pair(tmp_path, capsys):
    original = _receipt(tmp_path, 0)
    correction = _receipt(tmp_path, 1)
    citation = _xml(0).replace("31-101", "31-103").replace(_IDS[0], _PROC).replace(
        "<html>", "<html>31-101 LOT-0002 https://private.invalid/external ")
    ordinary = _receipt(tmp_path, 0, citation, _BASE + "01/31-103.xml")
    # The first search omits the still-unindexed correction even though its bytes are on disk.
    indexed = [ordinary, original]
    pending = _invoke(_command(tmp_path, indexed, complete=False), capsys)
    assert pending["status"] == "incomplete" and pending["candidates"] == []
    earlier = _invoke(_command(tmp_path, indexed), capsys)
    assert earlier["status"] == "no_match_in_index" and earlier["source_watermark"] is None
    rows = [ordinary, correction, original, correction]
    cmd = _command(tmp_path, rows)
    frozen = _snapshot(tmp_path)
    result = _invoke(["--json", *cmd], capsys)
    assert _invoke(cmd, capsys) == result and frozen == _snapshot(tmp_path)
    assert result["status"] == "candidates_for_review" and result["duplicates"] == 1
    assert result["source_identity_authenticated"] is result["run_identity_authenticated"] is False
    assert result["applied"] is result["published"] is False
    assert result["original"]["slot"] == 3 and result["original"]["sha256"] == original["content_sha256"]
    candidate, = result["candidates"]
    assert candidate["slot"] == 2 and candidate["sha256"] == correction["content_sha256"]
    assert candidate["parent_locator"].endswith("/ChangedNoticeIdentifier")
    assert candidate["idweb_locator"].endswith("/ANNONCE_ANTERIEUR/IDWEB")
    assert "TenderSubmissionDeadlinePeriod" in candidate["deadline_locator"]
    assert all(text not in json.dumps(result) for text in (str(tmp_path), _BASE, _PROC, "private.invalid", "confirm_sha256"))
    reordered = _invoke(_command(tmp_path, list(reversed(rows))), capsys)
    assert reordered["candidates"][0]["candidate_id"] == candidate["candidate_id"]
    for lot in ["LOT-0001", "LOT-0003"]:
        other = _invoke(_command(tmp_path, rows, lot=lot), capsys)
        assert other["status"] == "no_match_in_index" and other["candidates"] == []


@pytest.mark.parametrize("variant", ["missing", "changed", "migrated", "duplicate", "swapped"])
def test_all_technical_identities_precede_lot_selection(tmp_path, capsys, variant):
    before, after = _whole_xml(0), _whole_xml(1)
    if variant == "changed":
        after = after.replace("<b:ID>1</b:ID>", "<b:ID>5</b:ID>")
    if variant == "migrated":
        # No forward conflict: the new holder never had an internal number and the old one now lacks it.
        before = before.replace("<b:ID>1</b:ID>", "")
        after = after.replace("<b:ID>1</b:ID>", "<b:ID>7</b:ID>")
    if variant == "duplicate":
        after = after.replace("<a:ProcurementProject><b:Name", "<a:ProcurementProject><b:ID>1</b:ID><b:Name")
    if variant == "swapped":
        after = after.replace("<b:ID>1</b:ID>", "<b:ID>7</b:ID>")
        after = after.replace("<a:ProcurementProject><b:Name", "<a:ProcurementProject><b:ID>1</b:ID><b:Name")
    first, second = _receipt(tmp_path, 0, before), _receipt(tmp_path, 1, after)
    for lot in ("LOT-0027", "LOT-0088"):
        cmd = _command(tmp_path, [second, first, second], lot=lot)
        frozen = _snapshot(tmp_path)
        result = _invoke(cmd, capsys)
        assert frozen == _snapshot(tmp_path)
        if variant == "missing":
            assert result["status"] == "candidates_for_review" and result["duplicates"] == 1
            assert len(result["candidates"]) == 1
        else:
            assert result["status"] == "incomplete" and not result["candidates"]


def test_original_alone_needs_unique_internal_identifiers(tmp_path, capsys):
    before = _whole_xml(0).replace("<b:ID>1</b:ID>", "<b:ID>7</b:ID>")
    result = _invoke(_command(tmp_path, [_receipt(tmp_path, 0, before)], lot="LOT-0027"), capsys)
    assert result["status"] == "incomplete" and not result["candidates"] and "original" not in result


def test_daily_lot_is_structural_not_numeric_suffix_or_business_number(tmp_path, capsys):
    rows = [_receipt(tmp_path, i, _daily_xml(i), f"{_DAILY}0{i+1}/31-10{i+1}.xml") for i in (1, 0)]
    result = _invoke(_command(tmp_path, rows, lot="LOT-0049"), capsys)
    assert result["status"] == "candidates_for_review" and result["candidates"][0]["slot"] == 1
    mismatch = _invoke(_command(tmp_path, rows, lot="LOT-0017"), capsys)
    assert mismatch["status"] == "incomplete" and mismatch["reason"] == "original_or_lot_unverified"


@pytest.mark.parametrize(("old", "new"), [
    ("31-101", "31-198"), (_IDS[0], _PROC), (_PROC, _IDS[1]),
    ("Lot n°2 :", "Lot n°9 :"), (_NOTE, _NOTE.replace("n°2", "n°1")),
    ("+02:00", "+01:00"), ("2031-07-22", "2031-07-18"), ("31-102", "31-198"),
])
def test_partial_links_wrong_source_or_scope_never_produce_a_candidate(tmp_path, capsys, old, new):
    xml = _xml(1).replace(old, new)
    assert xml != _xml(1)
    rows = [_receipt(tmp_path, 0), _receipt(tmp_path, 1, xml)]
    result = _invoke(_command(tmp_path, rows), capsys)
    assert result["status"] == "incomplete" and result["candidates"] == []
    assert result["reason"] in ("conflicting_link", "material_unverified")


@pytest.mark.parametrize("variant", ["web", "revision", "sibling"])
def test_different_bytes_or_multiple_direct_successors_never_pick_a_winner(tmp_path, capsys, variant):
    rows = [_receipt(tmp_path, 0), _receipt(tmp_path, 1)]
    web = "31-102" if variant == "web" else "31-103"
    changed = _xml(1).replace("31-102", web).replace("2031-07-22", "2031-07-23")
    if variant != "revision":
        changed = changed.replace(_IDS[1], "01234567-8888-9999-0000-0123456789ab")
    rows.append(_receipt(tmp_path, 1, changed, _BASE + f"02/{web}.xml"))
    for ordered in (rows, list(reversed(rows))):
        result = _invoke(_command(tmp_path, ordered), capsys)
        assert result["status"] == "incomplete" and result["candidates"] == []
        assert result["reason"] == ("ambiguous_successor" if variant == "sibling" else "ambiguous_identity")


@pytest.mark.parametrize("variant", ["missing_original", "correction_as_original", "interrupted", "missing",
                                     "changed", "unsupported", "size", "hash"])
def test_unverified_is_neither_absence_nor_publication(tmp_path, capsys, variant):
    first, second = _receipt(tmp_path, 0), _receipt(tmp_path, 1)
    path = next((tmp_path / "raw").glob(second["request_fingerprint"] + "_*"))
    if variant == "missing":
        path.unlink()
    if variant == "changed":
        path.write_bytes(path.read_bytes().replace(b"2031-07-22", b"2031-07-24"))
    if variant == "unsupported":
        second = _receipt(tmp_path, 1, "<other>not a contract notice</other>")
    if variant == "size":
        second["size_bytes"] += 1
    if variant == "hash":
        second["content_sha256"] = second["content_sha256"][:12] + "a" * 52
    rows = [second] if variant == "missing_original" else [first, second]
    original = "31-102" if variant == "correction_as_original" else "31-101"
    cmd = _command(tmp_path, rows, complete=variant != "interrupted", original=original)
    snapshot = _snapshot(tmp_path)
    result = _invoke(cmd, capsys)
    assert _snapshot(tmp_path) == snapshot
    assert result["status"] == "incomplete" and result["candidates"] == []
    assert result["source_watermark"] is None and "confirm_sha256" not in result


def _invalid(cmd, capsys):
    with pytest.raises(SystemExit) as raised:
        main(["--json", *cmd])
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert raised.value.code == report["exit_code"] == 1 and report["ok"] is False
    assert all(s not in captured.out + captured.err for s in ("private.invalid", "secret-path", _BASE, cmd[2]))


@pytest.mark.parametrize("bad", [
    {"raw_path": "/tmp/secret-path"}, {"raw_path": "../secret-path"}, {"raw_path": "C:/secret-path"},
    {"raw_path": "//private.invalid/share"}, {"url": "https://private.invalid/secret-path"},
    {"url": _BASE + "01/31-101.xml?token=secret-path"}, {"final_url": _BASE + "01/31-102.xml"},
    {"content_type": "text/html"}, {"status_code": 304}, {"status_code": 200.0}, {"size_bytes": True},
    {"size_bytes": 0}, {"size_bytes": 2 * 1024 * 1024 + 1}, {"request_fingerprint": "a" * 64},
    {"content_sha256": "../secret-path"}, {"request_fingerprint": None}, {"url": []},
])
def test_manifest_cannot_redirect_or_expand_the_read_set(tmp_path, capsys, monkeypatch, bad):
    def unexpected(*args, **kwargs):
        pytest.fail("the full declaration must be checked before reading objects")

    monkeypatch.setattr("omnicrawler.services.tender_lookup.read_archived_source", unexpected)
    row = _receipt(tmp_path, 0)
    _invalid(_command(tmp_path, [row, {**row, **bad}]), capsys)


def test_index_pin_limits_unique_keys_and_unambiguous_cli(tmp_path, capsys, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unapproved snapshot")

    monkeypatch.setattr("omnicrawler.services.tender_lookup.read_archived_source", unexpected)
    row = _receipt(tmp_path, 0)
    for rows in ([], [row] * 33, [{**row, "size_bytes": 2 * 1024 * 1024}] * 9):
        _invalid(_command(tmp_path, rows), capsys)
    _invalid(_command(tmp_path, [row], complete="true"), capsys)
    cmd = _command(tmp_path, [row])
    _invalid([*cmd, "--lot", "LOT-0001"], capsys)
    _invalid([*cmd, "--original", "31-101"], capsys)
    _invalid([*cmd, "--index-sha256", cmd[-1]], capsys)
    _invalid([*cmd[:-1], "0" * 64], capsys)
    path = Path(cmd[2])
    original = path.read_bytes()
    for raw in [original + b" ", original.replace(b'"version":', b'"version":1,"version":'),
                original.replace(b'"url":', b'"url":"secret-path","url":'), b"\xff", b"{" * 5000,
                original.replace(b'"version": 1', b'"version": true'), b"x" * (128 * 1024 + 1)]:
        path.write_bytes(raw)
        approved = cmd[-1] if raw == original + b" " else hashlib.sha256(raw).hexdigest()
        _invalid([*cmd[:-1], approved], capsys)


def test_local_paths_cannot_expand_to_unapproved_entries(tmp_path, capsys):
    cmd = _command(tmp_path, [_receipt(tmp_path, 0)])
    for path in ["//private.invalid/secret-path", "../secret-path", r"\\private.invalid\secret-path"]:
        _invalid([*cmd[:2], path, *cmd[3:]], capsys)
    raw = tmp_path / "raw"
    obj, = raw.iterdir()
    (tmp_path / "secret-path").hardlink_to(obj)
    result = _invoke(cmd, capsys)
    assert result["status"] == "incomplete" and result["reason"] == "material_unverified"


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks on Windows requires extra privileges")
@pytest.mark.parametrize("variant", ["index", "directory", "object"])
def test_no_symlinked_document_or_ancestor(tmp_path, capsys, variant):
    cmd = _command(tmp_path, [_receipt(tmp_path, 0)])
    raw = tmp_path / "raw"
    obj, = raw.iterdir()
    path = {"index": Path(cmd[2]), "directory": raw, "object": obj}[variant]
    target = path.rename(tmp_path / "secret-path")
    path.symlink_to(target)
    if variant == "index":
        _invalid(cmd, capsys)
    else:
        result = _invoke(cmd, capsys)
        assert result["status"] == "incomplete" and result["reason"] == "material_unverified"


@pytest.mark.parametrize("mime", ["application/xml", "text/xml"])
def test_host_archived_receipts_use_the_native_filename_without_fallback(tmp_path, capsys, mime):
    from omnicrawler.core.config import load_config
    from omnicrawler.core.models import FetchResult
    from omnicrawler.pipeline import Pipeline

    # Use the ordinary archive writer and responses table, not the fixture filename helper.
    urls = [f"{_BASE}0{i+1}/31-10{i+1}.xml" for i in (0, 1)]
    job = tmp_path / "task.yaml"
    job.write_text(json.dumps({
        "project": {"name": "offline-lookup", "workspace": "work"},
        "source": {"kind": "crawl", "seeds": urls},
        "plugins": {"paths": [], "enabled_market_plugins": []},
        "incremental": {"archive_raw": True},
    }), encoding="utf-8")
    with Pipeline(load_config(job)) as pipe:
        run = pipe.state.start_run("offline-lookup", str(job))
        for i, url in enumerate(urls):
            response = FetchResult(CrawlRequest(url), url, 200, {"content-type": mime + "; charset=UTF-8"},
                                   _xml(i).encode(), 0.01)
            pipe._handle_result(run, response, 0, discover=False)
        pipe.state.finish_run(run, "succeeded", {})
        rows = pipe.state.rows(
            "SELECT url, final_url, request_fingerprint, status_code, content_type, size_bytes, content_sha256, raw_path "
            "FROM responses WHERE run_id=? ORDER BY id DESC", (run,))
        root = pipe.workspace
    assert len(rows) == 2
    raw = [Path(row.pop("raw_path")) for row in rows]
    assert all(path.parent == root / "raw" and path.is_file() for path in raw)
    cmd = _command(root, rows)
    frozen = _snapshot(root)
    result = _invoke(cmd, capsys)
    assert _snapshot(root) == frozen
    assert result["status"] == "candidates_for_review" and result["candidates"][0]["slot"] == 1
    # The same bytes at an unexpected suffix must not be read as a fallback.
    raw[0].rename(raw[0].with_suffix(".xml" if raw[0].suffix != ".xml" else ".xsl"))
    missing = _invoke(cmd, capsys)
    assert missing["status"] == "incomplete" and missing["reason"] == "material_unverified"


@pytest.mark.parametrize(("mime", "suffix"), [
    ("application/xml", ".xml"), ("application/xml", ".xsl"), ("text/xml", ".xml"),
    ("text/xml", ".xsl"), ("application/xml", ".html"), ("application/xml", None),
])
def test_mime_mapping_allows_one_exact_host_suffix_only(tmp_path, capsys, monkeypatch, mime, suffix):
    rows = [{**_receipt(tmp_path, i), "content_type": mime} for i in (0, 1)]
    if suffix:
        for path in list((tmp_path / "raw").glob("*.xml")):
            if suffix != ".xml":
                path.rename(path.with_suffix(suffix))
    monkeypatch.setattr("mimetypes.guess_extension", lambda kind: suffix)
    cmd = _command(tmp_path, rows)
    result = _invoke(cmd, capsys)
    if suffix == ".xml" or (mime == "application/xml" and suffix == ".xsl"):
        assert result["status"] == "candidates_for_review"
    else:
        assert result["status"] == "incomplete" and result["candidates"] == []
