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


def test_revocation_during_download_blocks_racing_publish(tmp_path: Path) -> None:
    import hashlib
    import io
    import threading
    import zipfile

    from omnicrawler.services.component_install import install_catalog_recipe
    from omnicrawler.services.component_recipe import current_architecture, recipe_digest

    payload = b"traineddata-bytes" * 4
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("chi_sim.traineddata", payload)
    zip_bytes = archive.getvalue()
    digest = hashlib.sha256(zip_bytes).hexdigest()
    recipe = {
        "schema": 1, "kind": "wheel-pack", "smoke": {"expect": ["ok"]},
        "name": "Race Pack", "version": "0.0.1", "description": "race fixture",
        "platforms": ["windows", "linux", "darwin"], "architectures": [current_architecture()],
        "python_abi": [],
        "artifacts": [{"url": "http://127.0.0.1:1/race.zip", "sha256": digest, "size": len(zip_bytes),
                       "extract_to": "tessdata", "include": ["chi_sim.traineddata"]}],
        "entry": {"path": "tessdata/chi_sim.traineddata", "protocol": "ocr-file-v1",
                  "engine": "tesseract", "runner": "worker-wheelpack"},
    }
    source = tmp_path / "market"
    recipe_file = source / "components" / "fake-ocr" / "recipe.json"
    recipe_file.parent.mkdir(parents=True)
    recipe_file.write_text(json.dumps(recipe), encoding="utf-8")
    expected_digest = recipe_digest(recipe)
    root = tmp_path / "components"
    gate, started = threading.Event(), threading.Event()
    lock, calls = threading.Lock(), [0]

    def downloading(_url: str, destination: Path) -> None:
        with lock:
            calls[0] += 1
            number = calls[0]
        destination.parent.mkdir(parents=True, exist_ok=True)
        if number == 1:
            started.set()
            assert gate.wait(10)
        destination.write_bytes(zip_bytes)

    racing_result: list[object] = []

    def racing() -> None:
        try:
            racing_result.append(install_catalog_recipe(
                str(source), "components/fake-ocr/recipe.json", expected_digest, root, downloader=downloading))
        except BaseException as exc:  # noqa: BLE001 - asserted below
            racing_result.append(exc)

    thread = threading.Thread(target=racing)
    thread.start()
    assert started.wait(10)
    first = install_catalog_recipe(str(source), "components/fake-ocr/recipe.json", expected_digest, root,
                                   downloader=downloading)
    revoke_catalog_installation(root, first["receipt_id"], expected_digest, reason="revoked while downloading",
                                actor="reviewer")
    uninstall_catalog_recipe(root, first["receipt_id"], expected_digest, confirmed=True)
    gate.set()
    thread.join(15)
    assert not thread.is_alive() and len(racing_result) == 1
    assert isinstance(racing_result[0], RecipeInstallError) and "撤销" in str(racing_result[0])
    assert list_catalog_installs(root) == []
