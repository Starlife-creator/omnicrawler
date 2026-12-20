"""Read-only component diagnostics. A market receipt is not a runtime lease."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from ..core.runtime_paths import application_dir, bundle_root
from .component_market_receipts import RecipeInstallError, list_catalog_installs


def local_market_components() -> list[dict[str, Any]]:
    """Use only the application's signed, bundled snapshot; preflight must never go online."""
    from ..plugins.signing import verify_bytes

    for base in dict.fromkeys((application_dir(), bundle_root())):
        snapshot, key = base / "market", base / "configs/plugin_trust.pub.pem"
        if not (snapshot / "catalog.json").is_file() or not key.is_file():
            continue
        try:
            raw = (snapshot / "catalog.json").read_bytes()
            signature = (snapshot / "catalog.json.sig").read_bytes()
            if not verify_bytes(raw, signature, str(key)):
                continue
            catalog = json.loads(raw)
        except (ImportError, OSError, ValueError):
            continue
        if isinstance(catalog, dict) and isinstance(catalog.get("components"), list):
            return [entry for entry in catalog["components"] if isinstance(entry, dict)]
    return []


def market_receipts(roots: tuple[Path, ...]) -> list[dict[str, Any]]:
    receipts: list[dict[str, Any]] = []
    for base in dict.fromkeys(roots):
        try:
            receipts.extend(list_catalog_installs(base))
        except (OSError, ValueError, RecipeInstallError):
            continue
    return receipts


def matches_catalog(receipt: dict[str, Any], entry: dict[str, Any]) -> bool:
    return all(receipt.get(key) == entry.get(key) for key in ("id", "version", "recipe_digest"))


def language_data_configured(receipt: dict[str, Any]) -> bool:
    configured = os.environ.get("TESSDATA_PREFIX")
    if not configured:
        return False
    try:
        return Path(configured).samefile(Path(receipt["path"]) / "tessdata")
    except OSError:
        return False


def verified_language_data(receipt: dict[str, Any], entry: dict[str, Any]) -> bool:
    """Check the bytes of the officially declared, single raw chi_sim resource.

    Only this *data* capability can be satisfied this way. Wheel-pack hashes cover
    archives, not expanded files or their imports, models, or native OCR protocol.
    """
    if receipt.get("revoked") is True:
        return False
    if (entry.get("id") != "tesseract-chi-sim" or entry.get("kind") != "data"
            or "text.ocr-language-chi-sim" not in (entry.get("provides") or [])
            or not matches_catalog(receipt, entry)):
        return False
    spec = entry.get("entry") or {}
    artifacts = entry.get("artifacts")
    if (not isinstance(spec, dict) or spec.get("path") != "tessdata/chi_sim.traineddata"
            or not isinstance(artifacts, list) or len(artifacts) != 1 or not isinstance(artifacts[0], dict)):
        return False
    artifact = artifacts[0]
    size, digest = artifact.get("size"), artifact.get("sha256")
    if type(size) is not int or not 0 < size <= 64 * 1024**2 or not isinstance(digest, str):
        return False
    directory = Path(receipt["path"])
    data = directory / "tessdata" / "chi_sim.traineddata"
    try:
        if any(p.is_symlink() or p.is_junction() for p in (directory, data.parent, data)):
            return False
        if not data.is_file() or data.stat().st_size != size:
            return False
        with data.open("rb") as stream:
            return hashlib.sha256(stream.read(size + 1)).hexdigest() == digest
    except OSError:
        return False
