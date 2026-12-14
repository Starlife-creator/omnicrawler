"""A local snapshot carries forward baseline values, never overwriting deliveries."""
from __future__ import annotations

import hashlib
import json

import pytest

from omnicrawler.cli import main


def _prepare(root):
    def revision(name, parent, lots):
        data = name.encode()
        (root / name).write_bytes(data)
        return {"revision": name, "parent": parent,
                "evidence": {"source": name, "sha256": hashlib.sha256(data).hexdigest()},
                "writes": [{"key": ["tender", k], "values": {"due": v, "note": name},
                            "locators": {"due": k, "note": k}} for k, v in lots]}

    bundle = {"schema_version": 1, "base_revision": "original",
              "selection": {"keys": [["tender", "b"]], "fields": ["due"]},
              "revisions": [revision("new", "original", [("b", "later"), ("a", "also changed")]),
                            revision("original", None, [("a", "old"), ("b", "old"), ("c", "old")])]}
    path, manifest = root / "input.json", root / "files.json"
    path.write_text(json.dumps(bundle), encoding="utf8")
    manifest.write_text(json.dumps({"original": "original", "new": "new"}), encoding="utf8")
    return path, manifest, root / "snapshot.json"


def test_snapshot_carries_forward_unselected_and_absent_rows(tmp_path, capsys):
    path, manifest, output = _prepare(tmp_path)
    main(["delivery", "revision-preview", str(path), "--materials", str(manifest)])
    digest = json.loads(capsys.readouterr().out)["input_sha256"]
    args = ["delivery", "revision-export", str(path), "--materials", str(manifest),
            "--input-sha256", digest, "--with-baseline", "--output", str(output)]
    main(args)
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    result = json.loads(output.read_bytes())
    assert result["change_counts"] == {"total_on_prefix": 4, "selected": 1}
    assert result["changes"][0]["before"]["value"] == "old"
    assert result["source_identity_authenticated"] is False
    a, b, c = [r["fields"] for r in result["records"]]
    assert a["due"]["revision"] == c["due"]["revision"] == b["note"]["revision"] == "original"
    assert b["due"]["value"] == "later" and b["due"]["revision"] == "new"
    main([*args[:-1], str(tmp_path / "again.json")])
    assert (tmp_path / "again.json").read_bytes() == output.read_bytes()


@pytest.mark.parametrize("case", ["stale", "tamper", "gap", "empty", "existing", "cancel", "unseen"])
def test_snapshot_never_replaces_prior_delivery(tmp_path, monkeypatch, case):
    from omnicrawler.services import revision_export as service

    path, manifest, output = _prepare(tmp_path)
    bundle = json.loads(path.read_bytes())
    if case == "gap":
        bundle["revisions"][0]["parent"] = "missing"
    if case == "empty":
        bundle["selection"]["keys"] = []
    if case == "unseen":
        bundle["revisions"][0]["writes"][0]["key"][-1] = "other"
        bundle["selection"]["keys"][0][-1] = "other"
    path.write_text(json.dumps(bundle), encoding="utf8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if case == "tamper":
        (tmp_path / "new").write_bytes(b"modified")
    if case == "existing":
        output.write_bytes(b"do not replace")
    if case == "stale":
        path.write_bytes(path.read_bytes() + b" ")
    if case == "cancel":
        def stop(*_args):
            raise KeyboardInterrupt
        monkeypatch.setattr(service, "_publish", stop)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(KeyboardInterrupt if case == "cancel" else (ValueError, FileExistsError)):
        service.export_revision_snapshot(path, manifest, digest, output)
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


def test_concurrent_creation_keeps_winner_and_allows_retry(tmp_path, monkeypatch):
    from omnicrawler.services import revision_export as service

    path, manifest, output = _prepare(tmp_path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    publish = service._publish

    def race(stage, target):
        target.write_bytes(b"another writer")
        publish(stage, target)

    with monkeypatch.context() as patch:
        patch.setattr(service, "_publish", race)
        with pytest.raises(FileExistsError):
            service.export_revision_snapshot(path, manifest, digest, output)
    assert output.read_bytes() == b"another writer"
    assert not list(tmp_path.glob(".revision-*"))
    receipt = service.export_revision_snapshot(path, manifest, digest, tmp_path / "retry.json")
    assert receipt["records"] == 3


def test_reordered_chain_retains_intermediate_evidence_and_explicit_null(tmp_path):
    from omnicrawler.services.revision_export import export_revision_snapshot

    path, manifest, output = _prepare(tmp_path)
    bundle = json.loads(path.read_bytes())
    (tmp_path / "final").write_bytes(b"final")
    files = json.loads(manifest.read_bytes())
    files["final"] = "final"
    manifest.write_text(json.dumps(files), encoding="utf8")
    bundle["revisions"].insert(0, {
        "revision": "final", "parent": "new",
        "evidence": {"source": "final", "sha256": hashlib.sha256(b"final").hexdigest()},
        "writes": [{"key": ["tender", "b"], "values": {"due": None}, "locators": {"due": "row/1"}}],
    })
    path.write_text(json.dumps(bundle), encoding="utf8")
    export_revision_snapshot(path, manifest, hashlib.sha256(path.read_bytes()).hexdigest(), output)
    report = json.loads(output.read_bytes())
    assert report["reviewed_chain"] == ["original", "new", "final"]
    first, second = report["changes"]
    assert first["after"] == second["before"]
    assert report["records"][1]["fields"]["due"] == second["after"]
    assert second["after"]["value"] is None
