from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.services.component_install import uninstall_catalog_recipe
from omnicrawler.services.component_market_receipts import (
    RecipeInstallError,
    leased_catalog_receipt,
    list_catalog_installs,
    revoke_catalog_installation,
)
from omnicrawler.services.component_recipe import recipe_directory_name


def _install(root: Path, token: str, *, version: str = "1.0.0", digest: str = "a" * 64) -> dict:
    store = root / ".market-installs"
    store.mkdir(parents=True, exist_ok=True)
    target = root / recipe_directory_name("fake-pack", version)
    target.mkdir()
    (target / ".omnicrawler-market-owner").write_bytes(token.encode("ascii"))
    record = {"schema": 1, "receipt_id": token, "id": "fake-pack", "name": "Fake", "version": version,
              "recipe_digest": digest}
    (store / f"{token}.json").write_text(json.dumps(record), encoding="utf-8")
    return record


def test_component_revocation_persists_across_reopen_uninstall_and_reinstall(tmp_path: Path) -> None:
    root = tmp_path / "components"
    token = "1" * 32
    record = _install(root, token)
    expected = list_catalog_installs(root)[0]
    with leased_catalog_receipt(root, expected) as leased:
        assert leased == Path(expected["path"])
    result = revoke_catalog_installation(root, token, "a" * 64, reason="bad artifact", actor="reviewer")
    assert result["status"] == "revoked"
    listed = list_catalog_installs(root)
    assert listed[0]["revoked"] is True and listed[0]["revocation_reason"] == "bad artifact"
    # The in-flight path was leased before revocation and remains readable.
    assert leased.is_dir() and (leased / ".omnicrawler-market-owner").is_file()
    with pytest.raises(RecipeInstallError, match="撤销"):
        with leased_catalog_receipt(root, expected):
            pass
    # Reopen is a fresh read: marker is durable; repeat revocation is idempotent.
    assert revoke_catalog_installation(root, token, "a" * 64, reason="ignored", actor="reviewer")["status"] == "already_revoked"
    removed = uninstall_catalog_recipe(root, token, "a" * 64, confirmed=True)
    assert (root / ".market-installs" / f"{token}.removed").is_dir()
    # Reinstall under a new receipt/version copy is still denied by the id+version marker.
    token2 = "2" * 32
    _install(root, token2)
    assert list_catalog_installs(root)[0]["revoked"] is True
    with pytest.raises(RecipeInstallError, match="撤销"):
        with leased_catalog_receipt(root, list_catalog_installs(root)[0]):
            pass
    assert record["version"] == "1.0.0" and removed["version"] == "1.0.0"


def test_component_revocation_requires_matching_receipt_and_reason(tmp_path: Path) -> None:
    root = tmp_path / "components"
    token = "3" * 32
    _install(root, token)
    with pytest.raises(RecipeInstallError):
        revoke_catalog_installation(root, token, "b" * 64, reason="mismatch", actor="reviewer")
    with pytest.raises(RecipeInstallError):
        revoke_catalog_installation(root, token, "a" * 64, reason="", actor="reviewer")
    assert list_catalog_installs(root)[0].get("revoked") is None
