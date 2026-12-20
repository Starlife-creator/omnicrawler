"""Verify the optional workflow; a smoke result or another project's install is not a document."""

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.errors import ConfigParseError
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.core.runtime_paths import application_dir
from omnicrawler.extraction.article_component import ArticleComponentExtractor
from omnicrawler.services import article_component as service
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.article_operation import MAX_HTML
from omnicrawler.services.component_install import install_catalog_recipe
from omnicrawler.services.component_market_inventory import local_market_components
from omnicrawler.state import StateStore

NOTE = "Greenhouse monitors recorded a steady rise in temperatures during the field trial."
ZH = "技术小组核对了三个温室的离线测量记录，并将结果归入本周报告。"
NAV = "UNRELATED_NAVIGATION_LINK"
PAGE = (
    f"<!doctype html><html><body><nav>{NAV}</nav><article><h1>Field notes</h1>"
    f"<p>{NOTE}</p><p>{ZH}</p><p>Inspectors returned to measure the same plants "
    "and confirmed the earlier readings.</p></article></body></html>"
)


def setup_task(root, extract):
    (root / "article.html").write_text(PAGE, encoding="utf-8")
    path = root / "task.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "project": {"root": ".", "workspace": "work"},
                "source": {"kind": "file", "local_files": ["article.html"]},
                "crawl": {"max_pages": 1, "max_depth": 0},
                "extract": extract,
                "outputs": {"directory": "output", "csv": True, "jsonl": True, "xlsx": False},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_default_does_not_consult_components(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "extract_article", lambda *args: pytest.fail("not selected"))
    result = ApplicationService(setup_task(tmp_path, {"mode": "html", "fields": {"heading": "h1"}})).run()
    assert (result["records"], result["errors"]) == (1, 0)
    item = json.loads(Path(result["export"]["files"]["jsonl"]).read_text(encoding="utf-8"))
    assert item["data"]["heading"] == "Field notes"
    assert "article_extraction" not in item.get("evidence", {})


def test_explicit_missing_component_is_not_successful_empty(tmp_path):
    result = ApplicationService(setup_task(tmp_path, {"extractor": "component-article"})).run()
    assert result["records"] == 0 and result["errors"] > 0
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        assert any("extract-article" in str(dict(row)) for row in state.rows("SELECT * FROM errors"))


@pytest.mark.parametrize(
    "rules",
    [
        {"fields": {"price": "strong"}},
        {"item_selector": "article"},
        {"fields": {"price": "strong"}, "item_selector": "article"},
    ],
)
def test_article_selector_conflict_is_reported_before_a_run(tmp_path, rules):
    task = setup_task(tmp_path, {"extractor": " Component-Article ", **rules})
    with pytest.raises(ConfigParseError, match="component-article") as exc:
        ApplicationService(task).run()
    for key in rules:
        assert f"extract.{key}" in str(exc.value)
    assert not (tmp_path / "work/state.sqlite3").exists()


def test_validate_cli_rejects_article_selector_conflict(tmp_path, capsys, monkeypatch):
    from omnicrawler.cli import main

    monkeypatch.chdir(tmp_path)
    task = setup_task(tmp_path, {"extractor": "component-article", "item_selector": "article"})
    with pytest.raises(SystemExit) as exc:
        main(["--json", "validate", "-c", str(task)])
    assert exc.value.code == 2
    report = json.loads(capsys.readouterr().out)
    assert "extract.item_selector" in str(report)
    assert not (tmp_path / "work/state.sqlite3").exists()


def test_article_runtime_guard_for_rules_added_after_config_load(tmp_path):
    config = load_config(
        setup_task(tmp_path, {"extractor": "component-article", "fields": {}, "item_selector": ""})
    )
    config.section("extract")["fields"] = {"price": "strong"}
    page = (tmp_path / "article.html").as_uri()
    response = FetchResult(CrawlRequest(page), page, 200, {"content-type": "text/html"}, PAGE.encode(), 0.0)
    extractor = ArticleComponentExtractor(
        config, decode_body=lambda result: pytest.fail("must reject before decoding")
    )
    with pytest.raises(ValueError, match=r"extract\.fields"):
        extractor.process(response)


@pytest.mark.parametrize(
    "value",
    ["https://example.invalid/page", "/tmp/example.html", "<" * (MAX_HTML + 1)],
    ids=["url", "path", "over-html-budget"],
)
def test_non_page_and_budget_rejected_before_lookup(tmp_path, monkeypatch, value):
    monkeypatch.setattr(service, "local_market_components", lambda: pytest.fail("unexpected lookup"))
    with pytest.raises(ValueError, match="HTML"):
        service.extract_article(tmp_path, value)


def test_editable_receipt_alone_never_authorizes_the_worker(tmp_path, monkeypatch):
    catalog = local_market_components()
    (entry,) = [x for x in catalog if x["id"] == "extract-article"]
    receipt = {k: entry[k] for k in ("id", "version", "recipe_digest")}
    receipt["path"] = str(tmp_path / "forged")
    monkeypatch.setattr(service, "market_receipts", lambda roots: [receipt])
    # This is a receipt guard test, not a check of the local platform's wheel ABI.
    monkeypatch.setattr(service, "check_compatibility", lambda recipe: recipe["artifacts"][:1])
    monkeypatch.setattr(service, "_capture_article_archive", lambda *_a: pytest.fail("unowned receipt read"))
    monkeypatch.setattr(service, "run_component", lambda *a, **kw: pytest.fail("no sources"))
    with pytest.raises(ValueError, match="安装凭据缺失或已变化"):
        service.extract_article(tmp_path, PAGE)


def test_official_wheels_reach_sqlite_jsonl_and_refuse_changed_source(tmp_path, monkeypatch):
    # Supply original wheels by SHA from a read-only cache; never download during tests.
    cache = os.environ.get("OMNI_TEST_ARTICLE_WHEEL_CACHE")
    if not cache:
        pytest.skip("official offline component wheels not provided")
    (entry,) = [x for x in local_market_components() if x["id"] == "extract-article"]
    by_url = {a["url"]: Path(cache) / a["sha256"] for a in entry["artifacts"]}
    project_components = tmp_path / "components"
    install = install_catalog_recipe(
        str(application_dir() / "market"),
        entry["recipe_file"],
        entry["recipe_digest"],
        project_components,
        downloader=lambda url, dest: shutil.copyfile(by_url[url], dest),
    )
    installed = Path(install["path"])
    # The normal install tree is intentionally not imported as business authority.
    (installed / "site-packages/trafilatura/__init__.py").write_text(
        "raise RuntimeError('editable tree was used')", encoding="utf-8"
    )
    monkeypatch.setenv("OMNICRAWL_COMPONENT_OPERATION", "invalid ambient value")
    result = ApplicationService(setup_task(tmp_path, {"extractor": "component-article"})).run()
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        assert (result["status"], result["records"], result["errors"]) == ("succeeded", 1, 0), [
            dict(row) for row in state.rows("SELECT * FROM errors")
        ]
        (dbrow,) = state.rows(
            "SELECT data_json, evidence_json FROM records WHERE run_id=?", (result["run_id"],)
        )
    output = json.loads(Path(result["export"]["files"]["jsonl"]).read_text(encoding="utf-8"))
    data = output["data"]
    assert data == json.loads(dbrow["data_json"])
    assert NOTE in data["text"] and ZH in data["text"] and NAV not in data["text"]
    receipt = json.loads(dbrow["evidence_json"])["article_extraction"]
    admitted_recipe = (application_dir() / "market" / entry["recipe_file"]).read_bytes()
    assert receipt == {
        "component": "extract-article",
        "operation": "extract.article/v1",
        "version": entry["version"],
        "recipe_digest": entry["recipe_digest"],
        "recipe_raw_sha256": hashlib.sha256(admitted_recipe).hexdigest(),
        "input_sha256": hashlib.sha256(PAGE.encode()).hexdigest(),
    }
    sources = installed / ".article-wheels"
    wheel = next(sources.iterdir())
    with wheel.open("r+b") as stream:
        leading = stream.read(1)
        stream.seek(0)
        stream.write(bytes([leading[0] ^ 1]))
    from omnicrawler.services.component_recipe import RecipeError

    with pytest.raises(RecipeError, match="哈希"):
        service.extract_article(tmp_path, PAGE)


def test_signed_fixture_runs_in_default_ci_without_external_wheels(tmp_path, monkeypatch):
    """Wire/protocol regression, not evidence of real trafilatura quality."""
    from zipfile import ZipFile

    from omnicrawler.plugins.signing import generate_keypair, sign_bytes
    from omnicrawler.services import component_market_inventory as inv
    from omnicrawler.services.component_recipe import (
        current_abi,
        current_architecture,
        current_platform,
        recipe_digest,
    )

    # Artificial libraries in a fixture wheel, with observable input/output. No
    # operation is ever selected from a string in the recipe or scraped page.
    wheel = tmp_path / "fixture-1.0-py3-none-any.whl"
    with ZipFile(wheel, "w") as f:
        f.writestr(
            "trafilatura/__init__.py",
            "import os\ndef extract(tree, **opts):\n"
            "    assert 'OMNI_TEST_NOT_FOR_COMPONENT' not in os.environ\n"
            "    return 'FIXTURE-WIRE' if 'Greenhouse' in tree else None\n",
        )
        f.writestr("lxml/__init__.py", "")
        f.writestr(
            "lxml/html.py",
            "def HTMLParser(**options):\n    return options\n"
            "def fromstring(b,parser):\n    assert parser['no_network']; return b.decode()\n",
        )
    app = tmp_path / "app"
    baseline = application_dir() / "market" / service._RECIPE
    recipe = json.loads(baseline.read_text(encoding="utf-8"))
    recipe.update(
        platforms=[current_platform()],
        architectures=[current_architecture()],
        python_abi=[current_abi()],
        artifacts=[
            {
                "url": "https://fixture.invalid/fixture-1.0-py3-none-any.whl",
                "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "size": wheel.stat().st_size,
                "format": "whl",
                "extract_to": "site-packages",
                "platforms": [current_platform()],
            }
        ],
    )
    market = app / "market"
    file = market / service._RECIPE
    file.parent.mkdir(parents=True)
    file.write_text(json.dumps(recipe), encoding="utf-8")
    entry = {
        "id": "extract-article",
        "recipe_file": service._RECIPE,
        "recipe_digest": recipe_digest(recipe),
        "kind": "wheel-pack",
        "version": recipe["version"],
        "provides": ["extract.article"],
    }
    raw = json.dumps({"components": [entry]}).encode()
    private, public = generate_keypair()
    (app / "configs").mkdir()
    (app / "configs/plugin_trust.pub.pem").write_bytes(public)
    (market / "catalog.json").write_bytes(raw)
    (market / "catalog.json.sig").write_bytes(sign_bytes(raw, private))
    for mod in (service, inv):
        monkeypatch.setattr(mod, "application_dir", lambda: app)
        monkeypatch.setattr(mod, "bundle_root", lambda: app)
    install_catalog_recipe(
        str(market),
        service._RECIPE,
        entry["recipe_digest"],
        tmp_path / "components",
        downloader=lambda url, dest: shutil.copyfile(wheel, dest),
    )
    monkeypatch.setenv("OMNI_TEST_NOT_FOR_COMPONENT", "synthetic-marker")
    result = ApplicationService(setup_task(tmp_path, {"extractor": "component-article"})).run()
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", 1, 0)
    item = json.loads(Path(result["export"]["files"]["jsonl"]).read_text(encoding="utf-8"))
    assert item["data"] == {"text": "FIXTURE-WIRE"}
    with pytest.raises(RuntimeError, match="未识别到正文"):
        service.extract_article(tmp_path, "<html><body></body></html>")
    monkeypatch.setattr(service, "run_component", lambda *a, **kw: {"ok": True, "payload_keys": ["html"]})
    with pytest.raises(ValueError, match="库加载探针"):
        service.extract_article(tmp_path, PAGE)
    (market / "catalog.json").write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="签名目录"):
        service.extract_article(tmp_path, PAGE)


def test_signed_fixture_shared_store_runs_article_extraction(tmp_path, monkeypatch):
    """Wire/protocol regression, not evidence of real trafilatura quality."""
    from zipfile import ZipFile

    from omnicrawler.plugins.signing import generate_keypair, sign_bytes
    from omnicrawler.services import component_market_inventory as inv
    from omnicrawler.services.component_recipe import (
        current_abi,
        current_architecture,
        current_platform,
        recipe_digest,
    )

    # Artificial libraries in a fixture wheel, with observable input/output. No
    # operation is ever selected from a string in the recipe or scraped page.
    wheel = tmp_path / "fixture-1.0-py3-none-any.whl"
    with ZipFile(wheel, "w") as f:
        f.writestr(
            "trafilatura/__init__.py",
            "import os\ndef extract(tree, **opts):\n"
            "    assert 'OMNI_TEST_NOT_FOR_COMPONENT' not in os.environ\n"
            "    return 'FIXTURE-WIRE' if 'Greenhouse' in tree else None\n",
        )
        f.writestr("lxml/__init__.py", "")
        f.writestr(
            "lxml/html.py",
            "def HTMLParser(**options):\n    return options\n"
            "def fromstring(b,parser):\n    assert parser['no_network']; return b.decode()\n",
        )
    app = tmp_path / "app"
    baseline = application_dir() / "market" / service._RECIPE
    recipe = json.loads(baseline.read_text(encoding="utf-8"))
    recipe.update(
        platforms=[current_platform()],
        architectures=[current_architecture()],
        python_abi=[current_abi()],
        artifacts=[
            {
                "url": "https://fixture.invalid/fixture-1.0-py3-none-any.whl",
                "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "size": wheel.stat().st_size,
                "format": "whl",
                "extract_to": "site-packages",
                "platforms": [current_platform()],
            }
        ],
    )
    market = app / "market"
    file = market / service._RECIPE
    file.parent.mkdir(parents=True)
    file.write_text(json.dumps(recipe), encoding="utf-8")
    entry = {
        "id": "extract-article",
        "recipe_file": service._RECIPE,
        "recipe_digest": recipe_digest(recipe),
        "kind": "wheel-pack",
        "version": recipe["version"],
        "provides": ["extract.article"],
    }
    raw = json.dumps({"components": [entry]}).encode()
    private, public = generate_keypair()
    (app / "configs").mkdir()
    (app / "configs/plugin_trust.pub.pem").write_bytes(public)
    (market / "catalog.json").write_bytes(raw)
    (market / "catalog.json.sig").write_bytes(sign_bytes(raw, private))
    for mod in (service, inv):
        monkeypatch.setattr(mod, "application_dir", lambda: app)
        monkeypatch.setattr(mod, "bundle_root", lambda: app)
    install_catalog_recipe(
        str(market),
        service._RECIPE,
        entry["recipe_digest"],
        tmp_path / "components",
        downloader=lambda url, dest: shutil.copyfile(wheel, dest),
        shared_store=tmp_path / "shared-store",
    )
    monkeypatch.setenv("OMNI_TEST_NOT_FOR_COMPONENT", "synthetic-marker")
    result = ApplicationService(setup_task(tmp_path, {"extractor": "component-article"})).run()
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", 1, 0)
    item = json.loads(Path(result["export"]["files"]["jsonl"]).read_text(encoding="utf-8"))
    assert item["data"] == {"text": "FIXTURE-WIRE"}
    with pytest.raises(RuntimeError, match="未识别到正文"):
        service.extract_article(tmp_path, "<html><body></body></html>")
    monkeypatch.setattr(service, "run_component", lambda *a, **kw: {"ok": True, "payload_keys": ["html"]})
    with pytest.raises(ValueError, match="库加载探针"):
        service.extract_article(tmp_path, PAGE)
    (market / "catalog.json").write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="签名目录"):
        service.extract_article(tmp_path, PAGE)


def _owned_inert_article_install(project, app, token):
    from omnicrawler.services.component_recipe import (
        current_abi,
        current_architecture,
        current_platform,
        recipe_digest,
        recipe_directory_name,
    )

    # Git-tracked public recipe structure, but preserve only inert bytes. No
    # trust store, executable wheel content, network, or real worker involved.
    recipe = json.loads((app / "market" / service._RECIPE).read_bytes())
    data = b"owned inert file-backed fixture\n"
    sha = hashlib.sha256(data).hexdigest()
    url = "https://fixture.invalid/fixture-1.0-py3-none-any.whl"
    recipe.update(
        platforms=[current_platform()],
        architectures=[current_architecture()],
        python_abi=[current_abi()],
        artifacts=[
            {
                "url": url,
                "sha256": sha,
                "size": len(data),
                "format": "whl",
                "extract_to": "site-packages",
                "platforms": [current_platform()],
            }
        ],
    )
    root = project / "components"
    store = root / ".market-installs"
    store.mkdir(parents=True, exist_ok=True)
    record = {
        "schema": 1,
        "receipt_id": token,
        "id": "extract-article",
        "name": recipe["name"],
        "version": recipe["version"],
        "recipe_digest": recipe_digest(recipe),
    }
    installed = root / recipe_directory_name(record["id"], record["version"])
    (installed / ".article-wheels").mkdir(parents=True)
    (installed / ".article-wheels" / sha).write_bytes(data)
    (installed / ".omnicrawler-market-owner").write_text(token, encoding="ascii")
    (store / f"{token}.json").write_text(json.dumps(record), encoding="utf-8")
    return root, record, recipe, installed, url, data


def test_article_pins_stock_uninstall_only_while_snapshotting(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from omnicrawler.core.file_lock import FileLockBusyError
    from omnicrawler.services import component_install
    from omnicrawler.services.component_registry import registry_lock

    root, record, recipe, installed, url, data = _owned_inert_article_install(
        tmp_path,
        application_dir(),
        "a" * 32,
    )
    recipe_bytes = json.dumps(recipe, ensure_ascii=False, indent=2).encode("utf-8")
    digest = hashlib.sha256(recipe_bytes).hexdigest()
    monkeypatch.setattr(service, "_signed_recipe", lambda _entry: (recipe, digest))
    monkeypatch.setattr(service, "local_market_components", lambda: [{**record, "kind": "wheel-pack"}])
    monkeypatch.setattr(component_install, "registry_lock", lambda p: registry_lock(p, timeout=0.2))
    capture = service._capture_article_archive
    steps = []

    def uninstall():
        return component_install.uninstall_catalog_recipe(
            root,
            record["receipt_id"],
            record["recipe_digest"],
            confirmed=True,
        )

    def snapshot(source, dest, artifact):
        # Exercise the real alternate uninstall task and the real OS lock,
        # with a short busy window so no machine timing assertion is needed.
        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(FileLockBusyError):
                pool.submit(uninstall).result(timeout=5)
        assert installed.is_dir()
        capture(source, dest, artifact)
        assert dest.read_bytes() == data
        steps.append("snapshot")

    def assemble(_recipe, workspace, *, downloader):
        assert steps == ["snapshot"]
        # Uninstall now succeeds even before assembly/worker starts. No further
        # read of the now-uninstalled original tree may serve the operation.
        retired = uninstall()
        assert not installed.exists() and Path(retired["recoverable_from"]).is_dir()
        artifact = workspace / "assembly-fixture.whl"
        downloader(url, artifact)
        assert artifact.read_bytes() == data
        steps.append("assembly")
        return {"path": str(workspace)}

    monkeypatch.setattr(service, "_capture_article_archive", snapshot)
    monkeypatch.setattr(service, "install_from_recipe", assemble)
    monkeypatch.setattr(service, "build_wheelpack_spec", lambda p: p)
    monkeypatch.setattr(
        service,
        "run_component",
        lambda *_a, **_kw: {
            "ok": True,
            "operation": service.OPERATION,
            "text": "inert fixture acknowledgement",
            "input_sha256": hashlib.sha256(PAGE.encode()).hexdigest(),
        },
    )
    body, receipt = service.extract_article(tmp_path, PAGE)
    assert body == "inert fixture acknowledgement"
    assert receipt["recipe_digest"] == record["recipe_digest"] and steps == ["snapshot", "assembly"]
    assert receipt["recipe_raw_sha256"] == digest


def test_article_old_receipt_does_not_authorize_reinstalled_name_and_version(tmp_path, monkeypatch):
    from omnicrawler.services.component_install import uninstall_catalog_recipe

    root, previous, recipe, installed, _, _ = _owned_inert_article_install(
        tmp_path,
        application_dir(),
        "a" * 32,
    )
    seen = {**previous, "path": str(installed)}
    uninstall_catalog_recipe(root, previous["receipt_id"], previous["recipe_digest"], confirmed=True)
    _, current, _, new_path, _, _ = _owned_inert_article_install(tmp_path, application_dir(), "b" * 32)
    assert previous["recipe_digest"] == current["recipe_digest"] and new_path == installed
    monkeypatch.setattr(service, "market_receipts", lambda _roots: [seen])
    recipe_bytes = json.dumps(recipe, ensure_ascii=False, indent=2).encode("utf-8")
    digest = hashlib.sha256(recipe_bytes).hexdigest()
    monkeypatch.setattr(service, "_signed_recipe", lambda _entry: (recipe, digest))
    monkeypatch.setattr(service, "local_market_components", lambda: [{**current, "kind": "wheel-pack"}])
    monkeypatch.setattr(service, "_capture_article_archive", lambda *_a: pytest.fail("stale capture"))
    with pytest.raises(ValueError, match="安装凭据缺失或已变化"):
        service.extract_article(tmp_path, PAGE)
