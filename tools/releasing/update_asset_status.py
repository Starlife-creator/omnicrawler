"""Check release manifest filenames, signatures, and agreement with the current build."""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path

_UNSIGNED_SUFFIX = ".unsigned.json"
_MAX_MANIFEST_BYTES = 16 * 1024**2


def expected_update_assets(directory: Path) -> set[str]:
    return {
        path.name.removesuffix(_UNSIGNED_SUFFIX) + ".json"
        for path in directory.glob(f"update-*{_UNSIGNED_SUFFIX}")
        if path.is_file()
    }


def count_published_updates(directory: Path, asset_names: Iterable[str]) -> int:
    return len(expected_update_assets(directory).intersection(asset_names))


def _read_manifest(path: Path) -> bytes:
    with path.open("rb") as stream:
        raw = stream.read(_MAX_MANIFEST_BYTES + 1)
    if len(raw) > _MAX_MANIFEST_BYTES:
        raise ValueError(f"Update manifest too large: {path.name}")
    return raw


def verify_downloaded_updates(
    expected_directory: Path, downloaded: Path, *, version: str, trusted_public_key: bytes,
) -> int:
    from omnicrawler.services.update_feed import canonical_feed_bytes, verify_feed_document

    expected = expected_update_assets(expected_directory)
    if not expected:
        raise ValueError("No expected update manifests")
    for name in sorted(expected):
        target = re.fullmatch(r"update-(windows|linux|macos)-([a-z0-9_-]+)\.json", name)
        if not target:
            raise ValueError(f"Unexpected update manifest filename: {name}")
        platform, edition = target.groups()
        raw = _read_manifest(downloaded / name)
        feed = verify_feed_document(raw, trusted_public_key=trusted_public_key)
        if (
            (feed.version, feed.platform, feed.edition) != (version, platform, edition)
            or feed.asset_for(platform, edition) is None
        ):
            raise ValueError(f"Update manifest does not match release version/platform/edition: {name}")
        # The signer only adds the signature. A valid manifest from a prior build
        # of this same tag can still refer to different archives or delta files.
        signed_document = json.loads(raw.decode("utf-8"))
        signed_document.pop("signature")
        unsigned_path = expected_directory / (name.removesuffix(".json") + _UNSIGNED_SUFFIX)
        unsigned_document = json.loads(_read_manifest(unsigned_path).decode("utf-8"))
        if not isinstance(unsigned_document, dict) or "signature" in unsigned_document:
            raise ValueError(f"Expected an unsigned update manifest: {unsigned_path.name}")
        if canonical_feed_bytes(signed_document) != canonical_feed_bytes(unsigned_document):
            raise ValueError(f"Signed update manifest differs from the current build: {name}")
    return len(expected)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--verify-downloaded", type=Path)
    parser.add_argument("--version", default="")
    parser.add_argument("--public-key", type=Path)
    args = parser.parse_args()
    if args.verify_downloaded is None:
        payload = json.load(sys.stdin)
        print(count_published_updates(args.directory, (item["name"] for item in payload["assets"])))
        return 0
    if not args.version or args.public_key is None:
        parser.error("--verify-downloaded also requires --version and --public-key")
    from omnicrawler.services.update_feed import UpdateFeedError, decode_public_key

    try:
        key = decode_public_key(str(args.public_key))
        if not key:
            raise ValueError("Update public key is required")
        count = verify_downloaded_updates(
            args.directory, args.verify_downloaded, version=args.version.removeprefix("v"), trusted_public_key=key,
        )
    except (OSError, UpdateFeedError, ValueError) as exc:
        print(f"Published update verification incomplete: {exc}", file=sys.stderr)
        return 1
    print(f"Verified {count} platform update manifests against the current build and bundled public key.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
