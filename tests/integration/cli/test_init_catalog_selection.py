"""The ID printed during template discovery must select the same editable project."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from omnicrawler import cli


def _cli(capsys, *args: str) -> dict:
    cli.main(["--json", *args])
    return json.loads(capsys.readouterr().out)


def _listed_id(capsys, query: str) -> str:
    listing = _cli(capsys, "templates", "list", "--query", query)
    [row] = [row for rows in listing["categories"].values() for row in rows]
    return row["id"]


def test_init_from_listed_builtin_id_is_an_editable_draft(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    template_id = _listed_id(capsys, "generic/local-files")
    assert template_id == "generic/local-files"

    result = _cli(capsys, "init", "offline", "--template", template_id)
    output = Path(result["created"])
    draft = yaml.safe_load(output.read_bytes())
    assert output == tmp_path / "configs" / "offline.yaml"
    assert draft["template"]["id"] == template_id
    assert draft["project"]["name"] == "offline"
    assert draft["project"]["workspace"] == "work/offline"
    assert draft["source"] == {"kind": "file", "local_root": "{{input_dir}}", "local_files": ["{{file_name}}"]}

    # init copies an editable draft, not a run; retrying can't overwrite the user's edits.
    output.write_text("# edited\n", encoding="utf-8")
    with pytest.raises(SystemExit) as duplicate:
        _cli(capsys, "init", "offline", "--template", template_id)
    assert duplicate.value.code == 1
    assert output.read_text(encoding="utf-8") == "# edited\n"


@pytest.mark.parametrize("directory", ["templates", "templates_installed"])
def test_init_from_listed_local_id_uses_catalog_content_not_filename(
    tmp_path: Path, monkeypatch, capsys, directory: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / directory / "example"
    folder.mkdir(parents=True)
    # The metadata ID, file name and display name are deliberately different.
    source = folder / "entry.yml"
    payload = yaml.safe_dump({
        "template": {"id": "local/offline-inventory", "name": "Inventory card"},
        "project": {"name": "starter", "workspace": "work/starter"},
        "source": {"kind": "file", "local_root": "inputs", "local_files": ["inventory.html"]},
    })
    source.write_text(payload, encoding="utf-8")
    template_id = _listed_id(capsys, "Inventory card")
    assert template_id == "local/offline-inventory"

    result = _cli(capsys, "init", "inventory", "--template", template_id, "--output", "drafts")
    draft = yaml.safe_load(Path(result["created"]).read_bytes())
    assert draft["project"] == {"name": "inventory", "workspace": "work/inventory"}
    assert draft["source"]["local_files"] == ["inventory.html"]
    assert draft["template"]["id"] == template_id
    assert source.read_text(encoding="utf-8") == payload

    # The directory is not a second file-name search path. A fuzzy display name is not an ID.
    with pytest.raises(SystemExit) as missing:
        _cli(capsys, "init", "wrong", "--template", "Inventory card", "--output", "unknown")
    assert missing.value.code == 1
    assert not (tmp_path / "unknown").exists()


def test_explicit_catalog_selection_and_builtin_compatibility_on_override(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "templates_installed"
    folder.mkdir()
    (folder / "override.yaml").write_text(yaml.safe_dump({
        "template": {"id": "generic/single-page", "name": "Local override"},
        "project": {"name": "override"},
        "source": {"kind": "file", "local_files": ["override.html"]},
    }), encoding="utf-8")
    selected = _listed_id(capsys, "Local override")
    for name, selector, kind in (
        ("selected", ["--template", selected], "file"),
        ("default", [], "static_html"),
        ("legacy", ["--template", "static_html"], "static_html"),
    ):
        result = _cli(capsys, "init", name, *selector)
        assert yaml.safe_load(Path(result["created"]).read_bytes())["source"]["kind"] == kind
