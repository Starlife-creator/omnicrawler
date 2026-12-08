"""CLI installs into a project, validates signatures and pins the viewed catalog entry."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from omnicrawler.commands.template_market_install import install_template
from omnicrawler.plugins import signing
from omnicrawler.plugins.market_client import verify_installed_template


@pytest.fixture
def registry(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    private, public = signing.generate_keypair()
    (tmp_path / "test.pub").write_bytes(public)
    data = b"project: {name: sample}\nsource: {kind: rest, seeds: []}\n"
    (source / "template.yaml").write_bytes(data)
    (source / "template.yaml.sig").write_bytes(signing.sign_bytes(data, private))
    entry = {
        "id": "demo/sample",
        "name": "Sample",
        "version": "1.0.0",
        "publisher": "fixture",
        "category": "fixture",
        "summary": "Fixture",
        "template_file": "template.yaml",
        "signature_file": "template.yaml.sig",
        "compatible_core": ">=1.0.0",
        "signature_algorithm": "ed25519",
    }
    body = json.dumps({"schema_version": 1, "sequence": 1, "templates": [entry], "plugins": []}).encode()
    (source / "catalog.json").write_bytes(body)
    (source / "catalog.json.sig").write_bytes(signing.sign_bytes(body, private))
    config = tmp_path / "task.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "project": {"name": "sample", "root": str(tmp_path)},
                "source": {"kind": "rest", "seeds": ["https://example.invalid"]},
                "plugins": {"catalog_url": "source", "trust_public_key": "test.pub"},
            }
        ),
        encoding="utf8",
    )
    return source, config


def test_signed_cli_install_can_be_discovered_but_not_overwritten(registry, monkeypatch, tmp_path):
    from omnicrawler.cli._main import build_parser
    from omnicrawler.commands import template

    src, conf = registry
    args = build_parser().parse_args(
        ["templates", "install", "demo/sample", "-c", str(conf), "--expect-version", "1.0.0"]
    )
    elsewhere = tmp_path / "outside"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    got = install_template(
        args.template_id, config_path=args.config, catalog=args.catalog, version=args.expect_version
    )
    assert got["verified"] and got["version"] == "1.0.0"
    assert Path(got["installed"]).parent == tmp_path / "templates_installed/demo/sample"
    assert verify_installed_template(
        tmp_path / "templates_installed", "demo/sample", str(tmp_path / "test.pub")
    )[0]
    monkeypatch.chdir(tmp_path)
    assert template.execute("list", query="demo/sample")["user"] == 1
    with pytest.raises(FileExistsError):
        install_template("demo/sample", config_path=str(conf), catalog=str(src), version="")


def test_wrong_version_and_bad_signature_do_not_install(registry, tmp_path):
    src, conf = registry
    with pytest.raises(ValueError, match="版本"):
        install_template("demo/sample", config_path=str(conf), catalog=str(src), version="2.0.0")
    (src / "template.yaml").write_text("tampered", encoding="utf8")
    with pytest.raises(PermissionError):
        install_template("demo/sample", config_path=str(conf), catalog=str(src), version="1.0.0")
    assert not (tmp_path / "templates_installed/demo/sample").exists()


def test_unknown_remote_and_disabled_sources_fail_before_install(registry):
    src, conf = registry
    with pytest.raises(ValueError, match="先在配置"):
        install_template(
            "demo/sample", config_path=str(conf), catalog="https://not-configured.invalid", version=""
        )
    raw = yaml.safe_load(conf.read_bytes())
    raw["plugins"]["catalogs"] = [{"url": str(src), "enabled": False}]
    conf.write_text(yaml.safe_dump(raw), encoding="utf8")
    with pytest.raises(ValueError, match="停用"):
        install_template("demo/sample", config_path=str(conf), catalog=str(src), version="")
