"""Verify installed market origin without reaching any remote services."""

import json
from datetime import UTC, datetime

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from omnicrawler.plugins import market_client
from omnicrawler.plugins.identity import UserIdentity
from omnicrawler.plugins.package_manifest import (
    CREATOR_SIGNATURE_NAME,
    MAINTAINER_SIGNATURE_NAME,
    MANIFEST_NAME,
    sign_creator_package,
)

_DEFAULT = "https://official.invalid/catalog"
_CUSTOM = "https://mirror.invalid/catalog?token=synthetic-test-token"
_ASSET = "https://assets.invalid/payload"


def _public(key):
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def _reverify(root, package_id, official, sources, template):
    return market_client.verify_market_installation(
        root, package_id, template=template, default_trust=official,
        default_sources=(_DEFAULT,), configured_sources=sources,
    )


@pytest.mark.parametrize("template", [False, True])
def test_custom_install_verifies_independently_of_catalog_selection(tmp_path, monkeypatch, template):
    primary = Ed25519PrivateKey.generate()
    secondary = Ed25519PrivateKey.generate()
    official = _public(primary)
    custom = _public(secondary)
    root = tmp_path / "installed"
    kind, file, package_id = ("templates", "template.yaml", "demo/item") if template else (
        "plugins", "plugin.py", "demo",
    )
    body = b"fixture"
    signature = f"{file}.sig"
    entry = {
        "id": package_id, "version": "1.0.0",
        ("template_file" if template else "plugin_file"): file,
        "signature_file": signature,
        **({} if template else {"source_base": _ASSET}),
    }

    def get_catalog(url, trust, **kwargs):
        assert (url, trust) == (_CUSTOM, custom)
        return {kind: [entry]}

    def fetch(url, name, **kwargs):
        assert url == (_CUSTOM if template else _ASSET)
        return {file: body, signature: secondary.sign(body)}[name]

    monkeypatch.setattr(market_client, "fetch_catalog_verified", get_catalog)
    monkeypatch.setattr(market_client, "fetch_resource", fetch)
    install = market_client.download_template_and_verify if template else market_client.download_and_verify
    install(package_id, _CUSTOM, root, custom)
    receipt = root / package_id / ".omnicrawler-install.json"
    metadata_text = receipt.read_text(encoding="utf-8")
    assert _CUSTOM not in metadata_text and "synthetic-test-token" not in metadata_text
    assert _ASSET not in metadata_text and "BEGIN PUBLIC KEY" not in metadata_text

    sources = [{"url": _DEFAULT, "trust": official}, {"url": _CUSTOM, "trust": custom}]
    assert _reverify(root, package_id, official, sources, template) == (True, "verified")
    for no_original_source in [
        sources[:1],
        [sources[0], {**sources[1], "enabled": False}],
        [sources[0], {**sources[1], "trust": official}],  # Source key changed.
        [sources[0], {**sources[1], "url": _CUSTOM + "2"}],  # Same host/key, different source.
    ]:
        ok, reason = _reverify(root, package_id, official, no_original_source, template)
        assert not ok and "重新安装" in reason

    metadata = json.loads(metadata_text)
    payload = root / package_id / file
    payload.write_bytes(b"changed")
    ok, reason = _reverify(root, package_id, official, sources, template)
    assert not ok and "哈希" in reason
    payload.write_bytes(body)

    # Previous releases have no origin. Only the configured default key can
    # still independently prove its signature; custom roots are not guessed.
    origin = metadata.pop("market_origin")
    receipt.write_text(json.dumps(metadata), encoding="utf-8")
    assert not _reverify(root, package_id, official, sources, template)[0]
    (payload.parent / signature).write_bytes(primary.sign(body))
    assert _reverify(root, package_id, official, sources, template)[0]

    # A present, malformed receipt must never bypass provenance via the default key.
    receipt.write_text(json.dumps({**metadata, "market_origin": {**origin, "maintainer_sha256": official}}),
                       encoding="utf-8")
    assert not _reverify(root, package_id, official, sources, template)[0]


def test_template_market_reverifies_signed_manifest_and_sample(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "template.yaml").write_text("template: {id: demo, version: '1.0.0'}", encoding="utf-8")
    (source / "sample.txt").write_text("fixture", encoding="utf-8")
    creator = UserIdentity("fixture", Ed25519PrivateKey.generate(), datetime.now(UTC))
    verified = sign_creator_package(
        source, package_type="template", package_id="demo", version="1.0.0", identity=creator,
    )
    key = Ed25519PrivateKey.generate()
    (source / MAINTAINER_SIGNATURE_NAME).write_bytes(key.sign((source / MANIFEST_NAME).read_bytes()))
    (source / "template.yaml.sig").write_bytes(key.sign((source / "template.yaml").read_bytes()))
    trust = _public(key)
    official = _public(Ed25519PrivateKey.generate())
    entry = {
        "id": "demo", "version": "1.0.0", "package_manifest_sha256": verified.manifest_sha256,
        "package_manifest_file": MANIFEST_NAME, "creator_package_signature_file": CREATOR_SIGNATURE_NAME,
        "maintainer_package_signature_file": MAINTAINER_SIGNATURE_NAME, "signature_file": "template.yaml.sig",
    }

    monkeypatch.setattr(market_client, "fetch_catalog_verified", lambda *args, **kwargs: {"templates": [entry]})
    monkeypatch.setattr(market_client, "fetch_resource", lambda url, rel, **kwargs: (source / rel).read_bytes())
    root = tmp_path / "installed"
    market_client.download_template_and_verify("demo", _CUSTOM, root, trust)
    sources = [{"url": _CUSTOM, "trust": trust}]
    assert _reverify(root, "demo", official, sources, True) == (True, "verified-package")
    (root / "demo" / "sample.txt").write_text("modified", encoding="utf-8")
    assert not _reverify(root, "demo", official, sources, True)[0]



@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("success", ["sample", "details", "preview", "parameters", "values", "render", "save", "write", "success"]),
        ("preview_no", ["sample", "details", "preview"]),
        ("parameters_cancel", ["sample", "details", "preview", "parameters"]),
        ("save_cancel", ["sample", "details", "preview", "parameters", "values", "render", "save"]),
        ("write_error", ["sample", "details", "preview", "parameters", "values", "render", "save", "write", "warning"]),
    ],
)
def test_template_trial_click_reaches_separate_draft_save(tmp_path, monkeypatch, case, expected):
    from types import SimpleNamespace

    import yaml

    pytest.importorskip("PySide6.QtWidgets")
    from omnicrawler.gui.views import template_market, template_parameters
    from omnicrawler.services import market_template_trial

    active = tmp_path / "active.yaml"
    active_content = b"project: {task_id: existing}"
    active.write_bytes(active_content)
    draft = tmp_path / "separate.yaml"
    entry = {"id": "demo/item", "version": "1.0.0", "compatible_core": ">=0.0.1"}
    placeholders = {"query": {"type": "string"}}
    values = {"query": "owned sample"}
    record = SimpleNamespace(metadata=SimpleNamespace(placeholders=placeholders))
    rendered = {"project": {"task_id": "old"}}
    host = SimpleNamespace(
        _app_config=None,
        _catalog={"templates": [entry], "_source": _CUSTOM},
        _catalog_url=_DEFAULT,
        _trust_source="fixture",
        _selected_id=entry["id"],
        _dest_root=tmp_path,
        _entry_of=lambda key: entry if key == entry["id"] else None,
    )
    original_state = vars(host).copy()
    actions = []

    def render(selected_record, supplied_values, *, strict):
        assert selected_record is record and supplied_values == values and strict is True
        actions.append("render")
        return rendered

    def preview_sample(root, selected, trust):
        assert (root, selected, trust) == (tmp_path / entry["id"], entry, "fixture")
        actions.append("sample")
        return SimpleNamespace(render=render), record, {"ok": True, "actual_records": 1, "preview": "[{}]"}

    class PreviewDialog:
        StandardButton = template_market.QMessageBox.StandardButton

        def __init__(self, parent):
            assert parent is host

        def setDetailedText(self, details):
            assert details == "[{}]"
            actions.append("details")

        def __getattr__(self, name):
            assert name in {
                "setWindowTitle", "setText", "setInformativeText",
                "setStandardButtons", "setDefaultButton",
            }
            return lambda *_args: None

        def exec(self):
            actions.append("preview")
            return self.StandardButton.No if case == "preview_no" else self.StandardButton.Yes

    class ParameterDialog:
        def __init__(self, specs, initial, parent):
            assert specs is placeholders and initial == {} and parent is host

        def exec(self):
            actions.append("parameters")
            code = template_market.QDialog.DialogCode
            return code.Rejected if case == "parameters_cancel" else code.Accepted

        def values(self):
            actions.append("values")
            return values

    def choose_file(parent, *_args):
        assert parent is host
        actions.append("save")
        return ("" if case == "save_cancel" else str(draft), "YAML (*.yaml *.yml)")

    real_write = market_template_trial.write_new_draft

    def write(target, document):
        assert target == draft and document is rendered
        actions.append("write")
        if case == "write_error":
            raise OSError("synthetic write error")
        return real_write(target, document)

    def warning(message):
        assert "OSError" in message
        actions.append("warning")

    def success(_message):
        assert draft.is_file(), "A success toast must follow actual publication"
        actions.append("success")

    monkeypatch.setattr(market_template_trial, "preview_sample", preview_sample)
    monkeypatch.setattr(market_template_trial, "write_new_draft", write)
    monkeypatch.setattr(template_parameters, "TemplateParametersDialog", ParameterDialog)
    monkeypatch.setattr(template_market, "QMessageBox", PreviewDialog)
    monkeypatch.setattr(template_market, "QFileDialog", SimpleNamespace(getSaveFileName=choose_file))
    monkeypatch.setattr(template_market.ToastManager, "instance", lambda: SimpleNamespace(warning=warning, success=success))

    template_market.TemplateMarketView._preview_sample(host)

    assert actions == expected
    assert vars(host) == original_state
    assert active.read_bytes() == active_content
    if case == "success":
        assert "task_id" not in yaml.safe_load(draft.read_bytes())["project"]
    else:
        assert not draft.exists()
