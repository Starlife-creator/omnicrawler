from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from omnicrawler.services.component_shared_store import (
    bind_reference,
    collect_garbage,
    component_assembly_key,
    create_component_store,
    lease_assembly,
    open_component_store,
    release_reference,
    tree_digest,
    verify_assembly,
)


def _store(tmp_path):
    return create_component_store(tmp_path / "shared")


def _publish(store, key, text="payload"):
    base = store.root / "assemblies" / key
    tree = base / "tree"
    tree.mkdir(parents=True)
    (tree / "a.txt").write_text(text, encoding="utf-8")
    (base / "manifest.json").write_text(
        json.dumps(
            {"schema": 1, "store_id": store.store_id, "assembly_key": key, "tree_sha256": tree_digest(tree)}
        ),
        encoding="utf-8",
    )
    return tree


def _receipt(key, token="a" * 32):
    return {"receipt_id": token, "id": "x", "version": "1", "recipe_digest": "b" * 64, "assembly_key": key}


def test_same_name_different_digest_gets_distinct_keys(tmp_path):
    a = {
        "id": "x",
        "name": "X",
        "version": "1",
        "kind": "wheel-pack",
        "entry": {"path": "a"},
        "artifacts": [{"sha256": "1" * 64, "size": 1}],
    }
    b = {**a, "artifacts": [{"sha256": "2" * 64, "size": 1}]}
    assert component_assembly_key(a) != component_assembly_key(b)
    assert component_assembly_key(a) == component_assembly_key({**a})


def test_refs_keep_tree_lease_keeps_after_uninstall_and_last_release_gc(tmp_path):
    store = _store(tmp_path)
    key = "a" * 64
    tree = _publish(store, key)
    assert verify_assembly(store, key) == tree
    a, b = tmp_path / "project-a", tmp_path / "project-b"
    ra, rb = _receipt(key, "a" * 32), _receipt(key, "b" * 32)
    bind_reference(store, a, ra)
    bind_reference(store, b, rb)
    with lease_assembly(store, a, ra) as leased:
        assert leased == tree and tree.is_dir()
        release_reference(store, a, "a" * 32)
        release_reference(store, b, "b" * 32)
        assert collect_garbage(store)["removed_assemblies"] == 0 and tree.is_dir()
    assert tree.exists() is False
    assert collect_garbage(store)["removed_assemblies"] == 0


def test_bad_ref_lease_fails_closed_without_deleting_tree(tmp_path):
    store = _store(tmp_path)
    key = "c" * 64
    tree = _publish(store, key)
    bad = store.root / "refs" / "bad" / "bad.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        collect_garbage(store)
    assert tree.is_dir()


def test_expired_lease_collected_on_reopen(tmp_path):
    store = _store(tmp_path)
    key = "d" * 64
    tree = _publish(store, key)
    path = store.root / "leases" / "old.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "store_id": store.store_id,
                "assembly_key": key,
                "expires_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    reopened = open_component_store(tmp_path / "shared")
    assert collect_garbage(reopened, now=datetime.now(UTC))["removed_assemblies"] == 1 and not tree.exists()


def test_schema3_receipt_lists_only_with_valid_shared_tree_and_pointer(tmp_path):
    from omnicrawler.services.component_market_receipts import list_catalog_installs

    store = _store(tmp_path)
    key = "e" * 64
    tree = _publish(store, key)
    project = tmp_path / "project"
    project_store = project / ".market-installs"
    project_store.mkdir(parents=True)
    token = "c" * 32
    pointer = {"schema": 1, "store_id": store.store_id, "root": str(store.root)}
    (project_store / "shared-store.json").write_text(json.dumps(pointer), encoding="utf-8")
    receipt = {
        "schema": 3,
        "receipt_id": token,
        "id": "x",
        "name": "X",
        "version": "1",
        "recipe_digest": "b" * 64,
        "store_id": store.store_id,
        "assembly_key": key,
        "tree_sha256": tree_digest(tree),
    }
    (project_store / f"{token}.json").write_text(json.dumps(receipt), encoding="utf-8")
    assert list_catalog_installs(project)[0]["path"] == str(tree)
    (tree / "a.txt").write_text("tampered", encoding="utf-8")
    assert list_catalog_installs(project) == []


def test_schema3_lease_and_uninstall_release_ref_gc(tmp_path):
    from omnicrawler.services.component_install import uninstall_catalog_recipe
    from omnicrawler.services.component_market_receipts import leased_catalog_receipt, list_catalog_installs

    store = _store(tmp_path)
    key = "f" * 64
    tree = _publish(store, key)
    project = tmp_path / "project"
    project_store = project / ".market-installs"
    project_store.mkdir(parents=True)
    token = "d" * 32
    (project_store / "shared-store.json").write_text(
        json.dumps({"schema": 1, "store_id": store.store_id, "root": str(store.root)}), encoding="utf-8"
    )
    receipt = {
        "schema": 3,
        "receipt_id": token,
        "id": "x",
        "name": "X",
        "version": "1",
        "recipe_digest": "b" * 64,
        "store_id": store.store_id,
        "assembly_key": key,
        "tree_sha256": tree_digest(tree),
    }
    (project_store / f"{token}.json").write_text(json.dumps(receipt), encoding="utf-8")
    expected = list_catalog_installs(project)[0]
    bind_reference(store, project, expected)
    with leased_catalog_receipt(project, expected) as path:
        assert path == tree and tree.is_dir()
        assert len(list((store.root / "leases").glob("*.json"))) == 1
    assert len(list((store.root / "leases").glob("*.json"))) == 0
    result = uninstall_catalog_recipe(project, token, "b" * 64, confirmed=True)
    assert result["shared"] is True and not tree.exists()


def _local_recipe(tmp_path, payload: bytes | None = None):
    import hashlib
    import io
    import zipfile

    from omnicrawler.services.component_recipe import current_architecture, current_platform, recipe_digest

    payload = payload or (b"traineddata-bytes" * 4)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("chi_sim.traineddata", payload)
    zip_bytes = archive.getvalue()
    digest = hashlib.sha256(zip_bytes).hexdigest()
    recipe = {
        "schema": 1,
        "kind": "wheel-pack",
        "smoke": {"expect": ["ok"]},
        "name": "Shared Pack",
        "version": "0.0.1",
        "description": "shared fixture",
        "platforms": [current_platform()],
        "architectures": [current_architecture()],
        "python_abi": [],
        "artifacts": [
            {
                "url": "http://127.0.0.1:1/shared.zip",
                "sha256": digest,
                "size": len(zip_bytes),
                "extract_to": "tessdata",
                "include": ["chi_sim.traineddata"],
            }
        ],
        "entry": {
            "path": "tessdata/chi_sim.traineddata",
            "protocol": "ocr-file-v1",
            "engine": "tesseract",
            "runner": "worker-wheelpack",
        },
    }
    source = tmp_path / "market"
    recipe_file = source / "components" / "fake-ocr" / "recipe.json"
    recipe_file.parent.mkdir(parents=True)
    recipe_file.write_text(json.dumps(recipe), encoding="utf-8")
    return source, recipe, recipe_digest(recipe), zip_bytes


def test_install_shared_recipe_downloads_once_and_lists_two_projects(tmp_path):
    from omnicrawler.services.component_install import install_catalog_recipe
    from omnicrawler.services.component_market_receipts import list_catalog_installs

    source, _recipe, expected, zip_bytes = _local_recipe(tmp_path)
    calls = []

    def downloader(url, destination):
        calls.append(url)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(zip_bytes)

    shared = tmp_path / "shared-store"
    first = install_catalog_recipe(
        str(source),
        "components/fake-ocr/recipe.json",
        expected,
        tmp_path / "a",
        downloader=downloader,
        shared_store=shared,
    )
    second = install_catalog_recipe(
        str(source),
        "components/fake-ocr/recipe.json",
        expected,
        tmp_path / "b",
        downloader=downloader,
        shared_store=shared,
    )
    assert len(calls) == 1
    assert first["shared"] is True and second["shared"] is True
    assert first["path"] == second["path"]
    a_list = list_catalog_installs(tmp_path / "a")
    b_list = list_catalog_installs(tmp_path / "b")
    assert a_list and b_list and a_list[0]["path"] == b_list[0]["path"]


def test_shared_same_id_version_different_digest_coexist_and_uninstall_one(tmp_path):
    from omnicrawler.services.component_install import install_catalog_recipe, uninstall_catalog_recipe
    from omnicrawler.services.component_market_receipts import list_catalog_installs

    source1, _recipe1, expected1, zip1 = _local_recipe(tmp_path / "one", b"first-bytes" * 8)
    source2, _recipe2, expected2, zip2 = _local_recipe(tmp_path / "two", b"second-bytes" * 8)

    def downloader(url, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(zip1 if "one" in str(source1) and url else zip2)

    shared = tmp_path / "shared"
    project = tmp_path / "project"
    first = install_catalog_recipe(
        str(source1),
        "components/fake-ocr/recipe.json",
        expected1,
        project,
        downloader=lambda u, d: (d.parent.mkdir(parents=True, exist_ok=True), d.write_bytes(zip1)),
        shared_store=shared,
    )
    second = install_catalog_recipe(
        str(source2),
        "components/fake-ocr/recipe.json",
        expected2,
        project,
        downloader=lambda u, d: (d.parent.mkdir(parents=True, exist_ok=True), d.write_bytes(zip2)),
        shared_store=shared,
    )
    assert first["path"] != second["path"]
    listed = list_catalog_installs(project)
    assert len(listed) == 2 and {x["assembly_key"] for x in listed} == {
        list_catalog_installs(project)[0]["assembly_key"],
    } | {x["assembly_key"] for x in listed}
    uninstall_catalog_recipe(project, first["receipt_id"], expected1, confirmed=True)
    assert (tmp_path / "shared" / "assemblies" / first["assembly_key"] / "tree").exists() is False
    assert (tmp_path / "shared" / "assemblies" / second["assembly_key"] / "tree").exists() is True


def test_schema3_live_lease_survives_both_project_uninstalls_until_exit(tmp_path):
    from omnicrawler.services.component_install import uninstall_catalog_recipe
    from omnicrawler.services.component_market_receipts import leased_catalog_receipt, list_catalog_installs

    store = _store(tmp_path)
    key = "9" * 64
    tree = _publish(store, key)
    projects = []
    expected = []
    for index, token in enumerate(("1" * 32, "2" * 32)):
        project = tmp_path / f"p{index}"
        ps = project / ".market-installs"
        ps.mkdir(parents=True)
        (ps / "shared-store.json").write_text(
            json.dumps({"schema": 1, "store_id": store.store_id, "root": str(store.root)}), encoding="utf-8"
        )
        receipt = {
            "schema": 3,
            "receipt_id": token,
            "id": "x",
            "name": "X",
            "version": "1",
            "recipe_digest": "b" * 64,
            "store_id": store.store_id,
            "assembly_key": key,
            "tree_sha256": tree_digest(tree),
        }
        (ps / f"{token}.json").write_text(json.dumps(receipt), encoding="utf-8")
        info = list_catalog_installs(project)[0]
        bind_reference(store, project, info)
        projects.append(project)
        expected.append(info)
    with leased_catalog_receipt(projects[0], expected[0]) as path:
        assert path == tree
        for project, info in zip(projects, expected, strict=True):
            uninstall_catalog_recipe(project, info["receipt_id"], info["recipe_digest"], confirmed=True)
        assert tree.is_dir()
    assert not tree.exists()


def test_slow_shared_build_does_not_block_unrelated_lease(tmp_path):
    import threading

    from omnicrawler.services.component_install import install_catalog_recipe
    from omnicrawler.services.component_market_receipts import leased_catalog_receipt, list_catalog_installs

    source_b, _rb, exp_b, zip_b = _local_recipe(tmp_path / "b", b"ready-bytes" * 8)
    source_a, _ra, exp_a, zip_a = _local_recipe(tmp_path / "a", b"slow-bytes" * 8)
    shared = tmp_path / "shared"
    project_b = tmp_path / "project-b"
    install_catalog_recipe(
        str(source_b),
        "components/fake-ocr/recipe.json",
        exp_b,
        project_b,
        downloader=lambda u, d: (d.parent.mkdir(parents=True, exist_ok=True), d.write_bytes(zip_b)),
        shared_store=shared,
    )
    expected_b = list_catalog_installs(project_b)[0]
    started, gate = threading.Event(), threading.Event()

    def slow_download(_url, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        started.set()
        assert gate.wait(10)
        destination.write_bytes(zip_a)

    def slow_install():
        install_catalog_recipe(
            str(source_a),
            "components/fake-ocr/recipe.json",
            exp_a,
            tmp_path / "project-a",
            downloader=slow_download,
            shared_store=shared,
        )

    worker = threading.Thread(target=slow_install)
    worker.start()
    assert started.wait(10)
    try:
        with leased_catalog_receipt(project_b, expected_b) as path:
            assert path.exists()
    finally:
        gate.set()
        worker.join(15)
    assert not worker.is_alive() and path.exists() is True


def test_concurrent_store_init_never_returns_divergent_ids_or_partial_json(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    root = tmp_path / "shared"
    with ThreadPoolExecutor(max_workers=32) as pool:
        stores = list(pool.map(lambda _index: create_component_store(root), range(64)))
    assert len({store.store_id for store in stores}) == 1
    assert open_component_store(root).store_id == stores[0].store_id


def test_shared_blob_resume_sends_range_and_validates(tmp_path):
    import hashlib
    from contextlib import contextmanager

    from omnicrawler.services.component_shared_store import ensure_shared_blob

    store = _store(tmp_path)
    data = b"abcdef"
    sha = hashlib.sha256(data).hexdigest()
    artifact = {"sha256": sha, "size": len(data), "url": "https://example.invalid/a"}
    partial = store.root / "partials" / f"{sha}.part"
    partial.parent.mkdir(parents=True)
    partial.write_bytes(b"abc")
    seen = []

    class Response:
        status = 206

        def __init__(self, body):
            self.body = body

        def read(self, _n=-1):
            body, self.body = self.body, b""
            return body

    @contextmanager
    def opener(url, headers=None):
        seen.append((url, headers))
        yield Response(data[3:] if headers and headers.get("Range") == "bytes=3-" else data)

    blob = ensure_shared_blob(store, artifact, opener=opener)
    assert seen[0] == ("https://example.invalid/a", {"Range": "bytes=3-"})
    assert blob.read_bytes() == data


def test_shared_blob_range_ignored_truncates_and_bad_partial_restarts(tmp_path):
    import hashlib
    from contextlib import contextmanager

    from omnicrawler.services.component_shared_store import ensure_shared_blob

    store = _store(tmp_path)
    data = b"abcdef"
    sha = hashlib.sha256(data).hexdigest()
    artifact = {"sha256": sha, "size": len(data), "url": "https://example.invalid/a"}
    partial = store.root / "partials" / f"{sha}.part"
    partial.parent.mkdir(parents=True)
    partial.write_bytes(b"abc")

    class Response:
        def __init__(self, body, status):
            self.body, self.status = body, status

        def read(self, _n=-1):
            body, self.body = self.body, b""
            return body

    @contextmanager
    def ignores_range(_url, headers=None):
        assert headers == {"Range": "bytes=3-"}
        yield Response(data, 200)

    assert ensure_shared_blob(store, artifact, opener=ignores_range).read_bytes() == data
    (store.root / "blobs" / "sha256" / sha).unlink()
    partial.parent.mkdir(parents=True, exist_ok=True)
    partial.write_bytes(b"badbad")
    calls = []

    @contextmanager
    def fresh(_url, headers=None):
        calls.append(headers)
        yield Response(data, 206 if headers else 200)

    assert ensure_shared_blob(store, artifact, opener=fresh).read_bytes() == data
    assert calls == [None]  # full-length bad partial is discarded before any Range request


def test_shared_blob_corrupt_cache_rebuilt_and_low_disk_keeps_partial(tmp_path, monkeypatch):
    import errno
    import hashlib
    from contextlib import contextmanager

    from omnicrawler.services import component_shared_store as shared

    store = _store(tmp_path)
    data = b"abcdef"
    sha = hashlib.sha256(data).hexdigest()
    artifact = {"sha256": sha, "size": len(data), "url": "https://example.invalid/a"}
    blob = store.root / "blobs" / "sha256" / sha
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b"badxxx")

    class Response:
        status = 200

        def __init__(self, body):
            self.body = body

        def read(self, _n=-1):
            body, self.body = self.body, b""
            return body

    @contextmanager
    def opener(_url, headers=None):
        yield Response(data)

    assert shared.ensure_shared_blob(store, artifact, opener=opener).read_bytes() == data
    partial = store.root / "partials" / f"{sha}.part"
    blob.unlink()
    partial.write_bytes(b"abc")
    layout = shared.shutil.disk_usage(partial.parent)
    monkeypatch.setattr(shared.shutil, "disk_usage", lambda _path: layout._replace(free=1))
    try:
        shared.ensure_shared_blob(store, artifact, opener=opener)
    except OSError as exc:
        assert exc.errno == errno.ENOSPC
    else:
        raise AssertionError("low disk must fail before writing")
    assert partial.read_bytes() == b"abc"


def test_concurrent_same_blob_different_assemblies_downloads_once(tmp_path):
    import hashlib
    import threading
    from contextlib import contextmanager

    from omnicrawler.services.component_shared_store import ensure_shared_blob

    store = _store(tmp_path)
    data = b"abcdef"
    sha = hashlib.sha256(data).hexdigest()
    artifact = {"sha256": sha, "size": len(data), "url": "https://example.invalid/a"}
    calls = []
    lock = threading.Lock()

    class Response:
        status = 200

        def __init__(self, body):
            self.body = body

        def read(self, _n=-1):
            body, self.body = self.body, b""
            return body

    @contextmanager
    def opener(_url, headers=None):
        with lock:
            calls.append(headers)
        yield Response(data)

    results, errors = [], []

    def worker():
        try:
            results.append(ensure_shared_blob(store, artifact, opener=opener))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not errors and len(results) == 16 and all(path.read_bytes() == data for path in results)
    assert calls == [None]  # blob-level lock makes only one writer fetch; others reuse CAS


def test_shared_blob_http416_discards_bad_partial_and_retries_without_range(tmp_path):
    import hashlib
    from contextlib import contextmanager

    from omnicrawler.services.component_shared_store import ensure_shared_blob

    store = _store(tmp_path)
    data = b"abcdef"
    sha = hashlib.sha256(data).hexdigest()
    artifact = {"sha256": sha, "size": len(data), "url": "https://example.invalid/a"}
    partial = store.root / "partials" / f"{sha}.part"
    partial.parent.mkdir(parents=True)
    partial.write_bytes(b"abc")
    calls = []

    class Response:
        status = 200

        def __init__(self, body):
            self.body = body

        def read(self, _n=-1):
            body, self.body = self.body, b""
            return body

    @contextmanager
    def opener(_url, headers=None):
        calls.append(headers)
        if headers:
            raise type("Http416", (Exception,), {"code": 416})()
        yield Response(data)

    assert ensure_shared_blob(store, artifact, opener=opener).read_bytes() == data
    assert calls == [{"Range": "bytes=3-"}, None]


def _variant_recipe(tmp_path, *, version, payload):
    import hashlib
    import io
    import zipfile

    from omnicrawler.services.component_recipe import current_architecture, current_platform, recipe_digest

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("chi_sim.traineddata", payload)
    zip_bytes = archive.getvalue()
    recipe = {
        "schema": 1, "kind": "wheel-pack", "smoke": {"expect": ["ok"]},
        "name": "Shared Pack", "version": version, "description": "shared fixture",
        "platforms": [current_platform()], "architectures": [current_architecture()],
        "python_abi": [],
        "artifacts": [{
            "url": "http://127.0.0.1:1/" + version + ".zip",
            "sha256": hashlib.sha256(zip_bytes).hexdigest(), "size": len(zip_bytes),
            "extract_to": "tessdata", "include": ["chi_sim.traineddata"],
        }],
        "entry": {"path": "tessdata/chi_sim.traineddata", "protocol": "ocr-file-v1",
                  "engine": "tesseract", "runner": "worker-wheelpack"},
    }
    source = tmp_path / ("market-" + version)
    path = source / "components" / "fake-ocr" / "recipe.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(recipe), encoding="utf-8")
    return source, recipe, recipe_digest(recipe), zip_bytes


def _writes(payload):
    def downloader(_url, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
    return downloader


def test_concurrent_two_project_first_install_downloads_once_and_reuses(tmp_path):
    import threading

    from omnicrawler.services.component_install import install_catalog_recipe, uninstall_catalog_recipe
    from omnicrawler.services.component_market_receipts import leased_catalog_receipt, list_catalog_installs

    source, _recipe, expected, zip_bytes = _local_recipe(tmp_path)
    shared = tmp_path / "shared"
    calls, lock = [], threading.Lock()
    started, gate = threading.Event(), threading.Event()

    def downloader(url, destination):
        with lock:
            calls.append(url)
        destination.parent.mkdir(parents=True, exist_ok=True)
        started.set()
        assert gate.wait(15)
        destination.write_bytes(zip_bytes)

    results, errors = {}, []

    def install(name):
        try:
            results[name] = install_catalog_recipe(
                str(source), "components/fake-ocr/recipe.json", expected, tmp_path / name,
                downloader=downloader, shared_store=shared,
            )
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    first = threading.Thread(target=install, args=("project-a",))
    first.start()
    assert started.wait(15)
    second = threading.Thread(target=install, args=("project-b",))
    second.start()
    assert gate.wait(0.6) is False and second.is_alive()  # poll across short lock waits
    gate.set()
    first.join(20)
    second.join(20)
    assert not errors and not first.is_alive() and not second.is_alive()
    assert len(calls) == 1
    assert results["project-a"]["path"] == results["project-b"]["path"]
    assert results["project-a"]["assembly_key"] == results["project-b"]["assembly_key"]
    a_info = list_catalog_installs(tmp_path / "project-a")[0]
    b_info = list_catalog_installs(tmp_path / "project-b")[0]
    assert a_info["receipt_id"] != b_info["receipt_id"] and a_info["path"] == b_info["path"]
    uninstall_catalog_recipe(tmp_path / "project-a", a_info["receipt_id"], expected, confirmed=True)
    reopened = open_component_store(shared)
    assert verify_assembly(reopened, results["project-b"]["assembly_key"]) is not None
    b_after = list_catalog_installs(tmp_path / "project-b")
    assert len(b_after) == 1
    with leased_catalog_receipt(tmp_path / "project-b", b_after[0]) as path:
        assert path.exists()
    uninstall_catalog_recipe(tmp_path / "project-b", b_info["receipt_id"], expected, confirmed=True)
    assert verify_assembly(reopened, results["project-b"]["assembly_key"]) is None


def test_two_versions_coexist_and_uninstall_one_keeps_the_other_readable(tmp_path):
    from omnicrawler.services.component_install import install_catalog_recipe, uninstall_catalog_recipe
    from omnicrawler.services.component_market_receipts import leased_catalog_receipt, list_catalog_installs

    shared = tmp_path / "shared"
    source1, _r1, expected1, zip1 = _variant_recipe(tmp_path, version="1.0.0", payload=b"version-one")
    source2, _r2, expected2, zip2 = _variant_recipe(tmp_path, version="2.0.0", payload=b"version-two")
    first = install_catalog_recipe(
        str(source1), "components/fake-ocr/recipe.json", expected1, tmp_path / "project-a",
        downloader=_writes(zip1), shared_store=shared,
    )
    second = install_catalog_recipe(
        str(source2), "components/fake-ocr/recipe.json", expected2, tmp_path / "project-b",
        downloader=_writes(zip2), shared_store=shared,
    )
    assert first["path"] != second["path"]
    uninstall_catalog_recipe(tmp_path / "project-a", first["receipt_id"], expected1, confirmed=True)
    reopened = open_component_store(shared)
    assert verify_assembly(reopened, first["assembly_key"]) is None
    b_after = list_catalog_installs(tmp_path / "project-b")
    assert len(b_after) == 1 and b_after[0]["version"] == "2.0.0"
    with leased_catalog_receipt(tmp_path / "project-b", b_after[0]) as path:
        assert path == Path(second["path"])
        assert (path / "tessdata" / "chi_sim.traineddata").read_bytes() == b"version-two"


def test_shared_install_rejects_corrupt_zip_and_leaves_no_usable_receipt(tmp_path):
    import hashlib
    import json as json_module

    from omnicrawler.services.component_install import install_catalog_recipe
    from omnicrawler.services.component_market_receipts import RecipeInstallError, list_catalog_installs
    from omnicrawler.services.component_recipe import current_architecture, current_platform, recipe_digest

    bad_bytes = b"this is not a zip archive"
    recipe = {
        "schema": 1, "kind": "wheel-pack", "smoke": {"expect": ["ok"]},
        "name": "Broken Pack", "version": "0.0.1", "description": "bad archive fixture",
        "platforms": [current_platform()], "architectures": [current_architecture()],
        "python_abi": [],
        "artifacts": [{
            "url": "http://127.0.0.1:1/broken.zip",
            "sha256": hashlib.sha256(bad_bytes).hexdigest(), "size": len(bad_bytes),
            "extract_to": "tessdata", "include": ["chi_sim.traineddata"],
        }],
        "entry": {"path": "tessdata/chi_sim.traineddata", "protocol": "ocr-file-v1",
                  "engine": "tesseract", "runner": "worker-wheelpack"},
    }
    source = tmp_path / "market-broken"
    path = source / "components" / "fake-ocr" / "recipe.json"
    path.parent.mkdir(parents=True)
    path.write_text(json_module.dumps(recipe), encoding="utf-8")
    shared = tmp_path / "shared"
    with pytest.raises(RecipeInstallError, match="装配失败"):
        install_catalog_recipe(
            str(source), "components/fake-ocr/recipe.json", recipe_digest(recipe), tmp_path / "project",
            downloader=_writes(bad_bytes), shared_store=shared,
        )
    assert list_catalog_installs(tmp_path / "project") == []
    assemblies = shared / "assemblies"
    assert not assemblies.exists() or not list(assemblies.iterdir())
    assert list((shared / "tmp").iterdir()) == [] if (shared / "tmp").exists() else True


def test_shared_install_rejects_mismatched_platform_and_bad_tree_blocks_reuse(tmp_path):
    import json as json_module

    from omnicrawler.services.component_install import install_catalog_recipe
    from omnicrawler.services.component_market_receipts import RecipeInstallError, list_catalog_installs
    from omnicrawler.services.component_recipe import (
        current_platform,
        recipe_digest,
    )

    platform = current_platform()
    other = "linux" if platform == "windows" else "windows"
    source, recipe, _expected, zip_bytes = _local_recipe(tmp_path)
    recipe = {**recipe, "platforms": [other]}
    path = source / "components" / "fake-ocr" / "recipe.json"
    path.write_text(json_module.dumps(recipe), encoding="utf-8")
    with pytest.raises(RecipeInstallError):
        install_catalog_recipe(
            str(source), "components/fake-ocr/recipe.json", recipe_digest(recipe), tmp_path / "project",
            downloader=_writes(zip_bytes), shared_store=tmp_path / "shared",
        )
    assert list_catalog_installs(tmp_path / "project") == []

    source2, recipe2, expected2, zip2 = _local_recipe(tmp_path / "ok")
    first = install_catalog_recipe(
        str(source2), "components/fake-ocr/recipe.json", expected2, tmp_path / "project-a",
        downloader=_writes(zip2), shared_store=tmp_path / "shared",
    )
    tree = Path(first["path"])
    (tree / "tessdata" / "chi_sim.traineddata").write_bytes(b"tampered")
    assert list_catalog_installs(tmp_path / "project-a") == []
    with pytest.raises(RecipeInstallError, match="不自动覆盖"):
        install_catalog_recipe(
            str(source2), "components/fake-ocr/recipe.json", expected2, tmp_path / "project-b",
            downloader=_writes(zip2), shared_store=tmp_path / "shared",
        )
    assert tree.is_dir()  # a damaged tree with a live ref is never silently repaired


def test_shared_revocation_survives_uninstall_and_reopen_then_reinstall_refused(tmp_path):
    from omnicrawler.services.component_install import install_catalog_recipe, uninstall_catalog_recipe
    from omnicrawler.services.component_market_receipts import (
        RecipeInstallError,
        list_catalog_installs,
        revoke_catalog_installation,
    )

    source, _recipe, expected, zip_bytes = _local_recipe(tmp_path)
    shared = tmp_path / "shared"
    project = tmp_path / "project"
    first = install_catalog_recipe(
        str(source), "components/fake-ocr/recipe.json", expected, project,
        downloader=_writes(zip_bytes), shared_store=shared,
    )
    revoke_catalog_installation(project, first["receipt_id"], expected, reason="bad model", actor="reviewer")
    uninstall_catalog_recipe(project, first["receipt_id"], expected, confirmed=True)
    assert list_catalog_installs(project) == []
    assert verify_assembly(open_component_store(shared), first["assembly_key"]) is None
    with pytest.raises(RecipeInstallError, match="撤销"):
        install_catalog_recipe(
            str(source), "components/fake-ocr/recipe.json", expected, project,
            downloader=_writes(zip_bytes), shared_store=shared,
        )


def test_low_disk_error_reports_exact_missing_bytes(tmp_path, monkeypatch):
    import hashlib
    from contextlib import contextmanager

    from omnicrawler.services import component_shared_store as store_module
    from omnicrawler.services.component_shared_store import SharedBlobDiskSpaceError, ensure_shared_blob

    store = _store(tmp_path)
    data = b"abcdefghij"
    sha = hashlib.sha256(data).hexdigest()
    artifact = {"sha256": sha, "size": len(data), "url": "https://example.invalid/a"}
    partial = store.root / "partials" / f"{sha}.part"
    partial.parent.mkdir(parents=True)
    partial.write_bytes(b"abc")
    layout = store_module.shutil.disk_usage(partial.parent)
    monkeypatch.setattr(store_module.shutil, "disk_usage", lambda _path: layout._replace(free=3))

    class Response:
        status = 200

        def __init__(self, body):
            self.body = body

        def read(self, _n=-1):
            body, self.body = self.body, b""
            return body

    @contextmanager
    def opener(_url, headers=None):
        yield Response(data[3:])

    with pytest.raises(SharedBlobDiskSpaceError) as caught:
        ensure_shared_blob(store, artifact, opener=opener)
    assert caught.value.needed_bytes == len(data) - 3
    assert caught.value.free_bytes == 3
    assert caught.value.missing_bytes == len(data) - 6
    assert str(len(data) - 6) in str(caught.value)
    assert partial.read_bytes() == b"abc"


def test_gc_does_not_delete_assembly_between_publish_and_ref(tmp_path, monkeypatch):
    import threading

    from omnicrawler.services import component_install as install_module
    from omnicrawler.services.component_install import install_catalog_recipe, uninstall_catalog_recipe
    from omnicrawler.services.component_market_receipts import list_catalog_installs
    from omnicrawler.services.component_shared_store import component_assembly_key

    source_b, recipe_b, expected_b, zip_b = _local_recipe(tmp_path / "b", b"b-bytes" * 8)
    source_a, recipe_a, expected_a, zip_a = _local_recipe(tmp_path / "a", b"a-bytes" * 8)
    shared = tmp_path / "shared"
    project_b = tmp_path / "project-b"
    install_catalog_recipe(
        str(source_b), "components/fake-ocr/recipe.json", expected_b, project_b,
        downloader=_writes(zip_b), shared_store=shared,
    )
    b_info = list_catalog_installs(project_b)[0]
    a_key = component_assembly_key(recipe_a, catalog_id="fake-ocr")
    gate, reached = threading.Event(), threading.Event()
    original_atomic = install_module.atomic_write

    def blocking_atomic(path, payload):
        if Path(path).name == "shared-store.json":
            reached.set()
            assert gate.wait(15)
        return original_atomic(path, payload)

    monkeypatch.setattr(install_module, "atomic_write", blocking_atomic)
    results, errors = [], []

    def install_a():
        try:
            results.append(install_catalog_recipe(
                str(source_a), "components/fake-ocr/recipe.json", expected_a, tmp_path / "project-a",
                downloader=_writes(zip_a), shared_store=shared,
            ))
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    thread = threading.Thread(target=install_a)
    thread.start()
    assert reached.wait(15)
    # Project A has published the assembly, but no ref/receipt exists yet.
    gc = uninstall_catalog_recipe(project_b, b_info["receipt_id"], expected_b, confirmed=True)
    store = open_component_store(shared)
    assert verify_assembly(store, a_key) is not None, "GC must not remove a publishing assembly"
    assert gc["gc"]["removed_assemblies"] == 1  # only the unreferenced project-B assembly
    gate.set()
    thread.join(20)
    assert not errors and not thread.is_alive()
    assert len(results) == 1 and results[0]["assembly_key"] == a_key
    listed = list_catalog_installs(tmp_path / "project-a")
    assert len(listed) == 1 and listed[0]["assembly_key"] == a_key
    assert verify_assembly(open_component_store(shared), a_key) is not None
    assert list((shared / "leases").glob("*.json")) == []
