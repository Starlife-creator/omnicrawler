from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from omnicrawler.plugins.identity import UserIdentity
from omnicrawler.plugins.package_manifest import (
    MAINTAINER_SIGNATURE_NAME,
    MANIFEST_NAME,
    sign_creator_package,
)
from omnicrawler.services.market_template_trial import preview_sample, write_new_draft


def test_signed_offline_sample_and_independent_draft(tmp_path: Path, monkeypatch):
    root = tmp_path / "installed"
    sample = root / "sample"
    sample.mkdir(parents=True)
    template = {
        "template": {"id": "fixture/demo", "name": "Fixture", "version": "1.0.0",
                     "placeholders": {"seed_url": {"type": "string", "required": True}}},
        "project": {"name": "fixture", "workspace": "work/old", "task_id": "old"},
        "source": {"kind": "static_html", "seeds": ["{{seed_url}}"]},
        "extract": {"mode": "json", "item_path": "$.items[*]", "fields": {"price": {"path": "price"}}},
    }
    (root / "template.yaml").write_text(yaml.safe_dump(template), encoding="utf8")
    (sample / "fixture.json").write_text('{"url":"https://example.invalid/items"}', encoding="utf8")
    body = sample / "body.txt"
    body.write_text('{"items":[{"price":7}]}', encoding="utf8")
    (sample / "expected.json").write_text('[{"price":7}]', encoding="utf8")
    creator = UserIdentity("fixture", Ed25519PrivateKey.generate(), datetime.now(UTC))
    signed = sign_creator_package(root, package_type="template", package_id="fixture/demo", version="1.0.0", identity=creator)
    maintainer = Ed25519PrivateKey.generate()
    (root / MAINTAINER_SIGNATURE_NAME).write_bytes(maintainer.sign((root / MANIFEST_NAME).read_bytes()))
    trust = maintainer.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    entry = {"compatible_core": ">=0.7.0", "id": signed.package_id, "version": signed.version, "package_manifest_sha256": signed.manifest_sha256}
    history = tmp_path / "history.db"
    monkeypatch.setenv("OMNICRAWL_TEMPLATE_CHECKS_PATH", str(history))
    catalog, record, result = preview_sample(root, entry, trust)
    assert result["ok"] and not result["network_accessed"]
    assert '"price": 7' in result["preview"]
    assert not history.exists()
    draft = tmp_path / "new.yaml"
    write_new_draft(draft, catalog.render(record, {"seed_url": "https://example.invalid/elsewhere"}))
    saved = yaml.safe_load(draft.read_bytes())
    assert "task_id" not in saved["project"] and saved["project"]["workspace"].startswith("work/draft-")
    assert saved["source"]["seeds"] == ["https://example.invalid/elsewhere"]
    with pytest.raises(FileExistsError):
        write_new_draft(draft, saved)
    with pytest.raises(ValueError, match="不一致"):
        preview_sample(root, {**entry, "version": "1.1.0"}, trust)
    with pytest.raises(ValueError, match="兼容性未知"):
        preview_sample(root, {k:v for k,v in entry.items() if k != "compatible_core"}, trust)
    with pytest.raises(ValueError, match="999.0.0"):
        preview_sample(root, {**entry, "compatible_core": ">=999.0.0"}, trust)
    with pytest.raises(ValueError, match="吊销"):
        preview_sample(root, {**entry, "revoked_versions": ["1.0.0"]}, trust)
    body.write_text("different", encoding="utf8")
    with pytest.raises(ValueError):
        preview_sample(root, entry, trust)
    body.unlink()
    with pytest.raises(FileNotFoundError):
        preview_sample(root, entry, trust)
