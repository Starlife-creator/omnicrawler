from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.plugins.plugin_dependency_check import plugin_component_requirements
from omnicrawler.services import component_market_inventory as inventory
from omnicrawler.services.component_install import install_catalog_recipe, list_catalog_installs
from omnicrawler.services.component_manager import ComponentManager
from omnicrawler.services.component_runtime import leased_ocr_runtime


def _consumer(root, needs):
    (root / "plugins_installed/demo").mkdir(parents=True)
    (root / "plugins_installed/demo/plugin.py").write_text("PLUGIN_METADATA = " + repr(
        {"name": "demo", "version": "1.0.0", "permissions": [], "requires_components": needs}), encoding="utf8")
    raw = {"source": {"kind": "demo"}, "plugins": {"enabled_market_plugins": ["demo"]}}
    return AppConfig(root / "p.yml", root, raw, root / "work")


def test_registry_preserves_data_kind_and_names_actual_candidates(tmp_path):
    config = _consumer(tmp_path, ["ocr.tesseract", "detect.filetype", "detect.unavailable"])
    path = tmp_path / "work/components"
    path.mkdir(parents=True)
    (path / "installed.json").write_text(json.dumps({"legacy-language": {"kind": "data",
        "provides": ["ocr.tesseract"]}}), encoding="utf8")
    _, missing, hint = plugin_component_requirements(config)[0]
    assert set(missing) == {"ocr.tesseract", "detect.filetype", "detect.unavailable"}
    assert "detect.filetype：本地已验签目录列出 filetype" in hint
    assert "市场里暂无" not in hint


def test_wrong_snapshot_signature_is_not_used_for_install_advice(tmp_path, monkeypatch):
    # Only the bundled pinned public key can authenticate a snapshot used by preflight.
    from omnicrawler.core.runtime_paths import application_dir

    (tmp_path / "market").mkdir()
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs/plugin_trust.pub.pem").write_bytes((application_dir()/"configs/plugin_trust.pub.pem").read_bytes())
    (tmp_path / "market/catalog.json").write_text('{"plugins":[],"components":[{"id":"not-trusted"}]}', encoding="utf8")
    (tmp_path / "market/catalog.json.sig").write_bytes(b"bad-signature")
    monkeypatch.setattr(inventory, "application_dir", lambda: tmp_path)
    monkeypatch.setattr(inventory, "bundle_root", lambda: tmp_path)
    assert inventory.local_market_components() == []


def test_signed_market_language_receipt_does_not_lease_ocr(tmp_path, monkeypatch):
    from omnicrawler.core.runtime_paths import application_dir

    base = application_dir()
    root = tmp_path / "components"
    lang = "text.ocr-language-chi-sim"
    config = _consumer(tmp_path, [lang, "ocr.tesseract"])
    entry = next(e for e in inventory.local_market_components() if e["id"] == "tesseract-chi-sim")
    # The main repo ships no weight files; use an optional already-present offline
    # runtime asset only if it matches the signed catalog. No download during tests.
    weight = base / ".runtime/tesseract/tessdata/chi_sim.traineddata"
    if not weight.is_file() or hashlib.sha256(weight.read_bytes()).hexdigest() != entry["artifacts"][0]["sha256"]:
        pytest.skip("Signed language bytes not present in this source checkout")
    install_catalog_recipe(str(base / "market"), entry["recipe_file"], entry["recipe_digest"], root,
                           downloader=lambda _url, dest: dest.write_bytes(weight.read_bytes()))
    receipt, = list_catalog_installs(root)
    assert inventory.verified_language_data(receipt, entry)
    manager = ComponentManager(tmp_path / "native", trusted_public_key=b"A" * 32)
    with pytest.raises(ValueError, match="市场组件.*不是可租用的原生 OCR"):
        with leased_ocr_runtime(entry["id"], engine="tesseract", manager=manager, market_root=root):
            pytest.fail("An inventory receipt is not a leased signed executable")
    target = Path(receipt["path"]) / entry["entry"]["path"]
    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)
    assert "中文语言文件已按签名快照校验" in plugin_component_requirements(config)[0][2]
    monkeypatch.setenv("TESSDATA_PREFIX", str(target.parent))
    assert lang not in plugin_component_requirements(config)[0][1]
    _exercise_available_engine(target.parent, tmp_path)
    with target.open("r+b") as stream:
        stream.write(b"!")
    assert lang in plugin_component_requirements(config)[0][1]


def _exercise_available_engine(tessdata, tmp_path):
    """Optional source checkout assets prove OCR, independently of the receipt and native broker."""
    from omnicrawler.core.runtime_paths import application_dir

    tesseract = application_dir() / ".runtime/tesseract/tesseract.exe"
    font = Path(os.environ.get("SystemRoot", "")) / "Fonts/msyh.ttc"
    if os.name != "nt" or not tesseract.is_file() or not font.is_file():
        return
    from PIL import Image, ImageDraw, ImageFont

    page = Image.new("RGB", (520, 95), "white")
    ImageDraw.Draw(page).text((15, 2), "中文测试", font=ImageFont.truetype(str(font), 60), fill="black")
    image = tmp_path / "generated.png"
    page.save(image)
    opts = {"encoding": "utf8", "capture_output": True, "check": True, "timeout": 45}
    result = subprocess.run([str(tesseract), str(image), "stdout", "-l", "chi_sim", "--psm", "7",
                             "--tessdata-dir", str(tessdata)], **opts)
    assert "".join(result.stdout.split()) == "中文测试"


def test_signed_synthetic_resource_requires_matching_bytes_and_consumer_path(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from omnicrawler.core.runtime_paths import application_dir
    from omnicrawler.services.component_recipe import recipe_digest

    original = application_dir() / "market/components/ocr/tesseract-chi-sim/recipe.json"
    recipe = json.loads(original.read_bytes())
    payload = b"synthetic language resource"
    digest = hashlib.sha256(payload).hexdigest()
    recipe["artifacts"][0].update(sha256=digest, size=len(payload))
    entry = {"id": recipe["id"], "version": recipe["version"], "kind": "data", "entry": recipe["entry"],
             "provides": recipe["provides"], "recipe_digest": recipe_digest(recipe),
             "recipe_file": "components/ocr/tesseract-chi-sim/recipe.json", "artifacts": recipe["artifacts"]}
    (tmp_path / "configs").mkdir()
    catalog = tmp_path / "market"
    origin = catalog / entry["recipe_file"]
    origin.parent.mkdir(parents=True)
    origin.write_text(json.dumps(recipe), encoding="utf8")
    key = Ed25519PrivateKey.generate()
    (tmp_path / "configs/plugin_trust.pub.pem").write_bytes(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    raw = json.dumps({"plugins": [], "components": [entry]}).encode()
    (catalog / "catalog.json").write_bytes(raw)
    (catalog / "catalog.json.sig").write_bytes(key.sign(raw))
    monkeypatch.setattr(inventory, "application_dir", lambda: tmp_path)
    monkeypatch.setattr(inventory, "bundle_root", lambda: tmp_path)
    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)
    config = _consumer(tmp_path, ["text.ocr-language-chi-sim", "ocr.tesseract"])
    install_catalog_recipe(str(catalog), entry["recipe_file"], entry["recipe_digest"], tmp_path / "components",
                           downloader=lambda _, dest: dest.write_bytes(payload))
    info, = list_catalog_installs(tmp_path / "components")
    target = Path(info["path"]) / "tessdata/chi_sim.traineddata"
    assert "中文语言文件已按签名快照校验" in plugin_component_requirements(config)[0][2]
    monkeypatch.setenv("TESSDATA_PREFIX", str(target.parent))
    assert plugin_component_requirements(config)[0][1] == ("ocr.tesseract",)
    target.write_bytes(b"x" * len(payload))
    assert "text.ocr-language-chi-sim" in plugin_component_requirements(config)[0][1]


def test_matching_wheel_receipt_is_install_evidence_not_plugin_readiness(tmp_path):
    # A genuine install receipt has this shape but does not describe callable wheel code.
    entry = next(e for e in inventory.local_market_components() if e["id"] == "filetype")
    root = tmp_path / "components"
    store = root / ".market-installs"
    store.mkdir(parents=True)
    token = "1" * 32
    receipt = {key: entry[key] for key in ("id", "version", "name", "recipe_digest")}
    receipt.update(receipt_id=token, schema=1, provides=["ocr.tesseract"])
    record = store / (token + ".json")
    record.write_text(json.dumps(receipt), encoding="utf8")
    directory = root / ("filetype-" + entry["version"])
    directory.mkdir()
    (directory / ".omnicrawler-market-owner").write_text(token, encoding="ascii")
    config = _consumer(tmp_path, ["detect.filetype", "ocr.tesseract"])
    _, missing, message = plugin_component_requirements(config)[0]
    assert missing == ("detect.filetype", "ocr.tesseract")
    assert "detect.filetype：已有匹配市场配方的安装凭据（filetype）" in message
    receipt["recipe_digest"] = "f" * 64
    record.write_text(json.dumps(receipt), encoding="utf8")
    assert "已有匹配市场配方的安装凭据" not in plugin_component_requirements(config)[0][2]
