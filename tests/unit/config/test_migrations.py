from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.migrations import CURRENT_CONFIG_VERSION, migrate_file


def test_legacy_config_is_migrated_without_losing_unknown_fields(tmp_path) -> None:
    old = tmp_path / "old.yaml"
    old.write_text(yaml.safe_dump({
        "seed_urls": ["https://example.org/feed.xml"],
        "source": {"kind": "rss"},
        "crawl": {"delay_seconds": 2},
        "output": {"csv": False},
        "plugin_paths": ["plugins/old.py"],
        "vendor_extension": {"keep": True},
    }), encoding="utf-8")
    migrated = tmp_path / "new.yaml"
    _path, notes = migrate_file(old, migrated)
    data = yaml.safe_load(migrated.read_text(encoding="utf-8"))

    assert data["config_version"] == CURRENT_CONFIG_VERSION
    assert data["source"] == {"kind": "feed", "seeds": ["https://example.org/feed.xml"]}
    assert data["http"]["delay_seconds"] == 2
    assert data["vendor_extension"]["keep"] is True
    assert notes

    config = load_config(migrated)
    assert config.source_kind == "feed"
    # S4.5 P3#129：迁移后旧键清理、新键生效
    assert config.raw["plugins"]["paths"] == ["plugins/old.py"]
    assert "plugin_paths" not in config.raw
    assert "seed_urls" not in config.raw
    assert "output" not in config.raw
    assert "delay_seconds" not in config.raw["crawl"]


_LEGACY = (
    b"# Keep the original for rollback.\n"
    b"config_version: 3\n"
    b"source: {kind: file, local_files: [sample.txt]}\n"
    b"output: {csv: false}\n"
)


@pytest.mark.parametrize("json_mode", [False, True])
def test_cli_cannot_force_migration_onto_its_input(
    tmp_path: Path, json_mode: bool, capsys: pytest.CaptureFixture[str],
) -> None:
    from omnicrawler.cli import main

    source = tmp_path / "original.yaml"
    source.write_bytes(_LEGACY)
    args = ["migrate", "-c", str(source), "-o", str(source), "--force"]
    with pytest.raises(SystemExit) as stopped:
        main([*args, "--json"] if json_mode else args)

    assert stopped.value.code == 2
    assert source.read_bytes() == _LEGACY
    out, err = capsys.readouterr()
    if json_mode:
        report = json.loads(out)
        assert report["ok"] is False and report["exit_code"] == 2
        assert report["error"]["reason"] == "config_invalid"
        assert report["error"]["is_retryable"] is False
        assert "--output" in report["error"]["suggestion"]
        assert "created" not in report
    else:
        assert "--output" in err


@pytest.mark.parametrize("link_type", ["symlink", "hardlink"])
def test_migration_rejects_alias_of_input(tmp_path: Path, link_type: str) -> None:
    source = tmp_path / "original.yaml"
    source.write_bytes(_LEGACY)
    alias = tmp_path / "alias.yaml"
    try:
        if link_type == "symlink":
            alias.symlink_to(source)
        else:
            alias.hardlink_to(source)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"{link_type} unavailable in test directory: {exc}")

    with pytest.raises(FileExistsError):
        migrate_file(source, alias, overwrite=True)
    assert source.read_bytes() == _LEGACY
    assert alias.samefile(source)


def test_force_only_replaces_an_independent_destination(tmp_path: Path) -> None:
    source = tmp_path / "original.yaml"
    source.write_bytes(_LEGACY)
    target = tmp_path / "migrated.yaml"
    target.write_text("# previous output\n", encoding="utf-8")

    with pytest.raises(FileExistsError):
        migrate_file(source, target)
    assert target.read_text(encoding="utf-8") == "# previous output\n"
    path, _ = migrate_file(source, target, overwrite=True)
    assert path == target
    assert source.read_bytes() == _LEGACY
    assert yaml.safe_load(target.read_bytes())["config_version"] == CURRENT_CONFIG_VERSION
    assert load_config(target).section("outputs")["csv"] is False
