"""Check exact release manifest filenames and independently verify downloaded manifests."""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path


def expected_update_assets(directory: Path) -> set[str]:
    suffix = ".unsigned.json"
    return {
        path.name.removesuffix(suffix) + ".json"
        for path in directory.glob(f"update-*{suffix}")
        if path.is_file()
    }


def count_published_updates(directory: Path, asset_names: Iterable[str]) -> int:
    return len(expected_update_assets(directory).intersection(asset_names))


def verify_downloaded_updates(
    expected_directory: Path, downloaded: Path, *, version: str, trusted_public_key: bytes,
) -> int:
    from omnicrawler.services.update_feed import verify_feed_document

    expected = expected_update_assets(expected_directory)
    if not expected:
        raise ValueError("No expected update manifests")
    for name in sorted(expected):
        target = re.fullmatch(r"update-(windows|linux|macos)-([a-z0-9_-]+)\.json", name)
        if not target:
            raise ValueError(f"Unexpected update manifest filename: {name}")
        platform, edition = target.groups()
        path = downloaded / name
        if path.stat().st_size > 16 * 1024**2:
            raise ValueError(f"Update manifest too large: {name}")
        feed = verify_feed_document(path.read_bytes(), trusted_public_key=trusted_public_key)
        if (
            (feed.version, feed.platform, feed.edition) != (version, platform, edition)
            or feed.asset_for(platform, edition) is None
        ):
            raise ValueError(f"Update manifest does not match release version/platform/edition: {name}")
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
    from omnicrawler.services.update_feed import decode_public_key

    try:
        key = decode_public_key(str(args.public_key))
        if not key:
            raise ValueError("Update public key is required")
        count = verify_downloaded_updates(
            args.directory, args.verify_downloaded, version=args.version.removeprefix("v"), trusted_public_key=key,
        )
    except (OSError, ValueError) as exc:
        print(f"Published update verification incomplete: {exc}", file=sys.stderr)
        return 1
    print(f"Verified {count} platform update manifests with the bundled public key.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
