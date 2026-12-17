"""Stage public portable configs and optional public materials from a pinned local Git commit."""

from __future__ import annotations

import argparse
import ast
import os
import re
import stat
import subprocess
from collections.abc import Iterator
from io import BytesIO
from itertools import chain
from pathlib import Path, PurePosixPath

PUBLIC_CONFIGS = (
    "component_trust.pub.pem",
    "full_pipeline.yaml",
    "logging.example.yaml",
    "metrics.example.yaml",
    "plugin_trust.pub.pem",
    "project.yaml",
    "update_trust.pub.pem",
)
_OBJECT_ID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _git(project_root: Path, *args: str, input_data: bytes | None = None) -> bytes:
    # Raw Git objects are the source of truth, not autocrlf, a replacement
    # object, the index, or a promisor remote that needs to fetch missing data.
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
    try:
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(project_root), *args],
            env=env,
            input=input_data,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError("portable configs require a complete local Git checkout at the pinned commit") from exc


def _public_blobs(project_root: Path, commit: str) -> dict[str, bytes]:
    paths = {f"configs/{name}": name for name in PUBLIC_CONFIGS}
    listing = _git(project_root, "ls-tree", "-rz", "--full-tree", commit, "--", *paths)
    blobs: dict[str, bytes] = {}
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        name = paths.get(os.fsdecode(path))
        if name is None or mode != b"100644" or kind != b"blob" or not _OBJECT_ID.fullmatch(oid):
            raise ValueError("portable configs must be explicitly allowed regular Git files (not links or gitlinks)")
        if name in blobs:
            raise ValueError("duplicate portable config entry")
        blobs[name] = _git(project_root, "cat-file", "blob", oid.decode("ascii"))
    if missing := set(PUBLIC_CONFIGS) - blobs.keys():
        raise ValueError(f"required public config is missing at pinned commit: {', '.join(sorted(missing))}")
    return blobs


# Include only current, repository-published examples and documentation.
_EXAMPLE_FILES = {"query_example.graphql", "scrapy_spider.py"}
_EXAMPLE_FAMILIES = {
    "announcement_changes": {".md", ".py", ".yaml"},
    "configs": {".yaml"},
    "literature_csl": {".jsonl", ".md", ".py"},
    "market_validation": {".md", ".py"},
    "ocr_data_lease": {".md", ".py"},
    "pdf_region_receipt": {".md", ".py"},
    "plugins": {".py", ".sig"},
    "quote_bounds": {".md", ".py"},
    "revision_links": {".py"},
    "sec_company_concept": {".json", ".md", ".py", ".yaml"},
    "seed_coverage": {".md", ".py"},
    "task_reuse": {".yaml"},
    "transform_offer": {".md", ".py"},
}
_DOC_FAMILIES = {"adr": {".md"}, "benchmarks": {".md", ".json"}, "examples": {".json"}}
_COMPONENT_REQUIRED = {
    "creator.identity", "creator.sig", "listing.md", "package.manifest.creator.sig",
    "package.manifest.json", "package.manifest.maintainer.sig", "recipe.json",
}
_COMPONENT_FILES = _COMPONENT_REQUIRED | {"deps.lock.json"}
_COMPONENT_FAMILIES = {"convert", "dedupe", "diff", "export", "extract", "ocr", "schedule", "text"}
_PUBLIC_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_RESERVED_WINDOWS_NAMES = {
    "aux", "con", "nul", "prn",
    *(f"com{index}" for index in range(1, 10)),
    *(f"lpt{index}" for index in range(1, 10)),
}


def _git_entries(listing: bytes) -> Iterator[tuple[str, bytes, bytes, bytes]]:
    for entry in listing.split(b"\0"):
        if entry:
            metadata, path = entry.split(b"\t", 1)
            mode, kind, oid = metadata.split()
            yield os.fsdecode(path), mode, kind, oid


def _require_blob(mode: bytes, kind: bytes, oid: bytes) -> None:
    if mode != b"100644" or kind != b"blob" or not _OBJECT_ID.fullmatch(oid):
        raise ValueError("portable public resources must be regular Git files, not links or gitlinks")


def _market_sync_items(project_root: Path, commit: str) -> frozenset[str]:
    # Read only the declaration from the pinned tool source. Importing the
    # market CLI would initialize product dependencies and is unnecessary here.
    pinned = "tools/market/sync_snapshot.py"
    entries = list(_git_entries(_git(project_root, "ls-tree", "-z", commit, "--", pinned)))
    if len(entries) != 1 or entries[0][0] != pinned:
        raise ValueError("missing market snapshot policy at the pinned commit")
    _, mode, kind, oid = entries[0]
    _require_blob(mode, kind, oid)
    source = _git(project_root, "cat-file", "blob", oid.decode("ascii"))
    try:
        candidates = [
            node.value for node in ast.parse(source).body if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "SYNC_ITEMS" for target in node.targets)
        ]
        if len(candidates) != 1:
            raise ValueError("missing unique SYNC_ITEMS")
        items = ast.literal_eval(candidates[0])
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise ValueError("market snapshot policy must declare literal SYNC_ITEMS") from exc
    if not isinstance(items, tuple) or not all(isinstance(item, str) for item in items):
        raise ValueError("invalid market snapshot SYNC_ITEMS")
    public = {"catalog.json", "catalog.json.sig", "authors", "keys", "components"}
    if len(items) != len(public) or set(items) != public:
        raise ValueError("market snapshot SYNC_ITEMS changed; review portable resource policy")
    return frozenset(items)


def _public_member(parts: tuple[str, ...], market_items: frozenset[str]) -> bool:
    if not all(
        _PUBLIC_NAME.fullmatch(part) and not part.endswith(".")
        and part.split(".", 1)[0].casefold() not in _RESERVED_WINDOWS_NAMES for part in parts
    ):
        return False
    if len(parts) < 2:
        return False
    root, family, *_ = parts
    extension = PurePosixPath(parts[-1]).suffix
    if root == "examples":
        return (family in _EXAMPLE_FILES if len(parts) == 2
                else extension in _EXAMPLE_FAMILIES.get(family, ()))
    if root == "docs":
        return (extension == ".md" if len(parts) == 2 else extension in _DOC_FAMILIES.get(family, ()))
    if root != "market" or family not in market_items:
        return False
    if family in {"catalog.json", "catalog.json.sig"}:
        return len(parts) == 2
    if family == "authors":
        return len(parts) == 3 and extension == ".yaml"
    if family == "keys":
        return len(parts) == 3 and (
            parts[2] == "plugin_trust.pub.pem"
            or re.fullmatch(r"(?:[a-f0-9]{32}|[a-f0-9]{64})\.pub\.pem", parts[2]) is not None
        )
    return len(parts) == 5 and parts[2] in _COMPONENT_FAMILIES and parts[-1] in _COMPONENT_FILES


def _resource_index(project_root: Path, commit: str) -> dict[str, bytes]:
    market_items = _market_sync_items(project_root, commit)
    trees = _git(project_root, "ls-tree", "-rz", "--full-tree", commit, "--",
                 "examples", "market", *(f"docs/{family}" for family in _DOC_FAMILIES))
    # Match the public release's existing root Markdown rule. Never descend
    # into either historical doc tree just to decide what to omit.
    top_docs = _git(project_root, "ls-tree", "-z", f"{commit}:docs")
    top_docs_entries = (("docs/" + name, mode, kind, oid)
                        for name, mode, kind, oid in _git_entries(top_docs) if name.endswith(".md"))

    selected: dict[str, bytes] = {}
    spelled: dict[str, str] = {}
    components: dict[tuple[str, ...], set[str]] = {}
    for path, mode, kind, oid in chain(_git_entries(trees), top_docs_entries):
        parts = tuple(path.split("/"))
        if not _public_member(parts, market_items):
            raise ValueError(f"unexpected path in pinned portable public resources: {path!r}")
        _require_blob(mode, kind, oid)
        for stop in range(1, len(parts) + 1):
            segment = "/".join(parts[:stop])
            if spelled.setdefault(segment.casefold(), segment) != segment:
                raise ValueError("portable resource paths collide on a case-insensitive filesystem")
        if path in selected:
            raise ValueError("duplicate portable public resource")
        selected[path] = oid
        if parts[:2] == ("market", "components"):
            components.setdefault(parts[:4], set()).add(parts[-1])

    required = {
        "docs/README.md", "docs/INSTALLATION.md", "docs/PORTABLE_PACKAGING.md", "docs/WINDOWS_PACKAGING.md",
        "market/catalog.json", "market/catalog.json.sig", "market/keys/plugin_trust.pub.pem",
        *(f"examples/{name}" for name in _EXAMPLE_FILES),
    }
    families = {tuple(path.split("/")[:2]) for path in selected}
    required_families = {
        *(("examples", name) for name in _EXAMPLE_FAMILIES),
        *(("docs", name) for name in _DOC_FAMILIES),
        *(("market", name) for name in market_items),
    }
    if not required <= selected.keys() or not required_families <= families:
        raise ValueError("pinned portable public resource family is missing or incomplete")
    if not components or any(not _COMPONENT_REQUIRED <= files for files in components.values()):
        raise ValueError("pinned portable component metadata is incomplete")
    return selected


def _read_resource_blobs(project_root: Path, selected: dict[str, bytes]) -> dict[str, bytes]:
    # Batch reduces more than 400 child processes to one without invoking
    # export-subst, worktree filters or any text transformations.
    ids = sorted(set(selected.values()))
    response = BytesIO(_git(project_root, "cat-file", "--batch", input_data=b"\n".join(ids) + b"\n"))
    values: dict[bytes, bytes] = {}
    for oid in ids:
        header = response.readline().split()
        if len(header) != 3 or header[:2] != [oid, b"blob"] or not header[2].isdigit():
            raise ValueError("missing or malformed Git blob for a portable public resource")
        length = int(header[2])
        if length > response.getbuffer().nbytes - response.tell():
            raise ValueError("incomplete Git blob for a portable public resource")
        value = response.read(length)
        if response.read(1) != b"\n":
            raise ValueError("incomplete Git blob for a portable public resource")
        values[oid] = value
    if response.read(1):
        raise ValueError("unexpected data after portable resource Git blobs")
    return {path: values[oid] for path, oid in selected.items()}


def _plain_staging_root(path: Path) -> Path:
    """Reject aliases along the existing path owned by the build, without resolving them."""
    if path.anchor and not path.is_absolute():
        raise ValueError("portable configs staging requires an unambiguous path")
    absolute = path.absolute()
    if ".." in absolute.parts:
        raise ValueError("portable configs staging path must not contain '..'")
    for directory in (*reversed(absolute.parents), absolute):
        status = directory.lstat()
        if (
            not stat.S_ISDIR(status.st_mode)
            or getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError(f"portable configs staging path is not a regular directory: {directory}")
    return absolute


def stage_portable_configs(
    project_root: Path, release_root: Path, commit: str, *, public_material: bool = False,
) -> int:
    if not commit.isascii() or not _OBJECT_ID.fullmatch(commit.encode("ascii")):
        raise ValueError("portable configs require the full pinned Git commit ID")
    project_root = project_root.resolve(strict=True)
    top = Path(os.fsdecode(_git(project_root, "rev-parse", "--show-toplevel").rstrip(b"\r\n"))).resolve()
    if project_root != top:
        raise ValueError("portable configs require the Git repository root")
    if _git(project_root, "rev-parse", "--verify", "HEAD^{commit}").strip() != commit.encode("ascii"):
        raise ValueError("Git HEAD changed after the portable build pinned its commit")
    # Validate all inputs before creating the destination. Existing entries,
    # including links (even dangling ones), must never be merged or overwritten.
    blobs = {f"configs/{name}": data for name, data in _public_blobs(project_root, commit).items()}
    if public_material:
        blobs.update(_read_resource_blobs(project_root, _resource_index(project_root, commit)))

    # The caller owns a fresh staging tree exclusively; check the complete
    # existing path at our write boundary, not the rest of the builder's tree.
    destination = _plain_staging_root(release_root)
    expected_roots = {relative.split("/", 1)[0] for relative in blobs}
    if overlap := sorted(expected_roots & {item.name.casefold() for item in destination.iterdir()}):
        raise FileExistsError(f"portable resource staging must not merge existing folders: {', '.join(overlap)}")
    for root in sorted(expected_roots):
        (destination / root).mkdir(exist_ok=False)
    for relative, content in blobs.items():
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            output.write(content)
    return len(blobs)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--release-root", required=True, type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--public-material", action="store_true", help="also stage public examples, market and docs")
    args = parser.parse_args()
    try:
        count = stage_portable_configs(
            args.project_root, args.release_root, args.commit, public_material=args.public_material,
        )
    except (OSError, ValueError) as exc:
        parser.exit(1, f"portable configs: {exc}\n")
    print(f"portable resources: staged {count} public files from {args.commit}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
