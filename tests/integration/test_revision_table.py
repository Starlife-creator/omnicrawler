"""Offline tests for native two-vintage integer CSV revision intake."""
from __future__ import annotations

import hashlib
import json

import pytest

from omnicrawler.cli import main
from omnicrawler.services import revision_export, revision_table
from omnicrawler.services.revision_materials import _verify_materials


def _sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def recipe(tmp_path):
    cfg = {
        "schema_version": 1, "source": "https://example.invalid:443/statistics",
        "series": "synthetic", "unit": "items", "key_column": "period",
        "value_field": "count", "versions": [],
    }
    for index, rows in enumerate(("a,4\nb,8\nc,9\n", "a,5\nb,8\nc,6\n"), 1):
        filename, column = f"v{index}.csv", f"count{index}"
        raw = (f"period,{column}\n" + rows).encode()
        if index == 2:  # Unmodified source bytes include both a BOM and CRLF.
            raw = b"\xef\xbb\xbf" + raw.replace(b"\n", b"\r\n")
        (tmp_path / filename).write_bytes(raw)
        cfg["versions"].append({"id": f"v{index}", "file": filename,
                                "sha256": _sha(raw), "value_column": column})
    path = tmp_path / "recipe.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


def test_native_cli_and_legacy_json_equivalence(recipe, capsys):
    args = ["delivery", "revision-table", str(recipe)]
    main(args)
    preview = json.loads(capsys.readouterr().out)
    target = recipe.with_name("output.json")
    token = preview["confirm_sha256"]
    main([*args, "--confirm", token, "--with-baseline", "-o", str(target)])
    receipt = json.loads(capsys.readouterr().out)
    expected = target.read_bytes()
    snapshot = json.loads(expected)
    assert [(r["key"][-1], r["after"]["value"]) for r in snapshot["changes"]] == [("a", 5), ("c", 6)]
    assert all(type(r["after"]["value"]) is int for r in snapshot["changes"])
    control = next(r["fields"]["count"] for r in snapshot["records"] if r["key"][-1] == "b")
    assert control["revision"] == "v1" and control["value"] == 8
    assert control["locator"] == "v1.csv:row=3:col=2:count1"
    for result in (preview, receipt):
        assert result["recipe_sha256"] == _sha(recipe.read_bytes())
        assert result["confirm_sha256"] == token
        assert len({token, result["recipe_sha256"], result["input_sha256"]}) == 3
        assert result["source_identity_authenticated"] is False and result["filesystem_snapshot"] is False
        assert result["csv_max_bytes_per_file"] == 256 * 1024
    assert receipt["sha256"] == _sha(expected) and receipt["output"] == target.name
    with pytest.raises(FileExistsError):
        revision_table.review_revision_table(recipe, confirm=token, with_baseline=True, output=target)
    assert target.read_bytes() == expected

    _, encoded, files, _, _ = revision_table._prepare(recipe)
    bundle, manifest = recipe.with_name("bundle.json"), recipe.with_name("files.json")
    bundle.write_bytes(encoded)
    manifest.write_text(json.dumps(files), encoding="utf-8")
    old_output = recipe.with_name("legacy.json")
    main(["delivery", "revision-export", str(bundle), "--materials", str(manifest),
          "--input-sha256", _sha(encoded), "--with-baseline", "--output", str(old_output)])
    legacy_receipt = json.loads(capsys.readouterr().out)
    assert old_output.read_bytes() == expected
    assert not {"recipe_sha256", "confirm_sha256", "csv_max_bytes_per_file"} & legacy_receipt.keys()


@pytest.mark.parametrize("mutation", ["digest", "limit"])
def test_native_final_verification_rejects_mutated_source(recipe, monkeypatch, mutation):
    token = revision_table.review_revision_table(recipe)["confirm_sha256"]
    material = recipe.with_name("v2.csv")
    before = material.read_bytes()
    target = recipe.with_name("output.json")
    verifier = revision_export._verify_materials

    def change_between_reads(bundle, files, root, **kwargs):
        assert kwargs["file_limit"] == 256 * 1024 and kwargs["total_limit"] == 512 * 1024
        if mutation == "limit":
            material.write_bytes(b"x" * (256 * 1024 + 1))
        else:
            material.write_bytes(before.replace(b"a,5", b"a,7"))
        try:
            return verifier(bundle, files, root, **kwargs)
        finally:
            material.write_bytes(before)

    monkeypatch.setattr(revision_export, "_verify_materials", change_between_reads)
    with pytest.raises(ValueError, match="超过指定字节上限" if mutation == "limit" else "摘要不一致"):
        revision_table.review_revision_table(recipe, confirm=token, with_baseline=True, output=target)
    assert not target.exists() and material.read_bytes() == before


@pytest.mark.parametrize("port", ["", "0", "65536", "bogus"])
def test_recipe_rejects_invalid_https_port(recipe, port):
    cfg = json.loads(recipe.read_bytes())
    cfg["source"] = f"https://example.invalid:{port}/statistics"
    recipe.write_text(json.dumps(cfg), encoding="utf-8")
    with pytest.raises(ValueError, match="HTTPS"):
        revision_table.review_revision_table(recipe)


@pytest.mark.parametrize(("file_limit", "total_limit"), [
    (None, 0), (None, -1), (None, True), (None, 1.5), (None, 128 * 1024 * 1024 + 1),
    (0, 1), (-1, 1), (True, 1), (0.5, 1), (2, 1),
])
def test_verifier_rejects_invalid_budgets_before_touching_materials(
    tmp_path, file_limit, total_limit,
):
    with pytest.raises(ValueError, match="预算"):
        _verify_materials({}, None, tmp_path, capture_limit=0,
                          file_limit=file_limit, total_limit=total_limit)


@pytest.mark.parametrize(("field", "message"), [("file", "各有一份"), ("id", "版本标签")])
def test_recipe_rejects_casefold_alias(recipe, field, message):
    cfg = json.loads(recipe.read_bytes())
    alias = cfg["versions"][0][field]
    cfg["versions"][1][field] = alias[0].swapcase() + alias[1:]
    recipe.write_text(json.dumps(cfg), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        revision_table.review_revision_table(recipe)


def test_recipe_whitespace_invalidates_old_confirmation(recipe):
    old = revision_table.review_revision_table(recipe)
    recipe.write_bytes(recipe.read_bytes() + b"\n")
    updated = revision_table.review_revision_table(recipe)
    assert updated["input_sha256"] == old["input_sha256"]
    assert updated["recipe_sha256"] != old["recipe_sha256"]
    assert updated["confirm_sha256"] != old["confirm_sha256"]
    output = recipe.with_name("stale.json")
    with pytest.raises(ValueError, match="核对当前声明"):
        revision_table.review_revision_table(
            recipe, confirm=old["confirm_sha256"], with_baseline=True, output=output,
        )
    assert not output.exists()
