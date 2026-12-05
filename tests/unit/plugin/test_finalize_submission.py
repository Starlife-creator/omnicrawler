from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from .conftest import MARKET_TOOLS

pytest.importorskip("cryptography")
if MARKET_TOOLS is None:
    pytest.skip("OmniCrawler-market 未 clone，跳过跨仓发布验证", allow_module_level=True)
assert MARKET_TOOLS is not None

from omnicrawler.plugins.identity import IdentityStore
from omnicrawler.plugins.market_client import download_and_verify, verify_installed
from omnicrawler.plugins.plugin_packaging import build_plugin_submission
from omnicrawler.plugins.signing import generate_keypair


def _finalize_args(submission_dir: Path, manifest: bytes, maintainer_key: Path) -> SimpleNamespace:
    """对齐 market finalize_submission CLI 的默认参数面——市场侧新增旗标时只改这一处。"""
    return SimpleNamespace(
        submission_dir=str(submission_dir),
        reviewed_manifest_sha256=hashlib.sha256(manifest).hexdigest(),
        maintainer_key=str(maintainer_key),
        market_id=None,
        reviewer=None,
        review_comment=None,
        review_decision="approved",
        registry=None,
    )


def test_finalize_args_helper_covers_market_cli_surface() -> None:
    """护栏：市场 finalize_submission 读的每个 args.* 都必须由 _finalize_args 提供。

    市场侧新增旗标而主仓 fixture 没跟，表现为 SimpleNamespace AttributeError；
    钉版（constraints/market-ref.txt）与最新市场仓都只要求本 fixture 是其超集。
    """
    source = (MARKET_TOOLS / "finalize_submission.py").read_text(encoding="utf-8")
    required = set(re.findall(r"args\.([a-z_][a-z0-9_]*)", source))
    provided = set(vars(_finalize_args(Path("s"), b"m", Path("k"))))
    assert required - provided == set(), f"市场侧新增旗标未进 fixture: {sorted(required - provided)}"


def test_maintainer_finalize_preserves_creator_package_and_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNICRAWL_SECRET_STORE_PATH", str(tmp_path / "secrets.bin"))
    monkeypatch.setenv("OMNICRAWL_KEYRING_DISABLE", "1")
    monkeypatch.setenv("OMNICRAWL_MASTER_PASSWORD", "test-master-key")
    monkeypatch.setattr("omnicrawler.plugins.trust.DEFAULT_TRUST_LIST", tmp_path / "trusted.json")
    IdentityStore().create("alice", "pw")
    package = tmp_path / "author" / "demo"
    package.mkdir(parents=True)
    (package / "plugin.py").write_text(
        "PLUGIN_METADATA={\n"
        "'name':'Demo','version':'1.0.0','description':'safe demo',\n"
        "'plugin_types':['source'],'permissions':[],'license':'MIT',\n"
        "'execution_mode':'subprocess','dependencies':[]}\n"
        # B2-2 门 4：声明了 source 类型就必须认 source.seed（return {} 桩会被判
        # 「提不出任何可接受的操作字面量」而拒）。
        "def handle(operation, payload):\n"
        "    if operation == 'source.seed': return {'requests': []}\n"
        "    return {'handled': False}\n",
        encoding="utf-8",
    )
    payload = build_plugin_submission(
        package, username="alice", password="pw", listing="# Demo\n"
    )
    market = tmp_path / "market"
    for rel, content in payload.items():
        target = market / Path(*rel.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    (market / "plugins").mkdir()
    (market / "templates").mkdir()
    (market / "authors").mkdir()
    (market / "keys").mkdir()
    private, public = generate_keypair()
    (market / "keys" / "plugin_trust.pub.pem").write_bytes(public)
    private_path = tmp_path / "maintainer-private.pem"
    private_path.write_bytes(private)
    submission_dir = next((market / "submissions").rglob("submission.json")).parent
    manifest_before = (submission_dir / "package.manifest.json").read_bytes()

    script = MARKET_TOOLS / "finalize_submission.py"
    spec = importlib.util.spec_from_file_location("finalize_submission_test", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "REGISTRY", market)

    # A wrong maintainer key must fail before creating or changing any market file.
    wrong_private, _ = generate_keypair()
    wrong_private_path = tmp_path / "wrong-maintainer-private.pem"
    wrong_private_path.write_bytes(wrong_private)
    before_wrong_key = {
        path.relative_to(market).as_posix(): path.read_bytes()
        for path in market.rglob("*")
        if path.is_file()
    }
    with pytest.raises(ValueError, match="维护者私钥与市场信任根不匹配"):
        module.finalize(_finalize_args(submission_dir, manifest_before, wrong_private_path))
    after_wrong_key = {
        path.relative_to(market).as_posix(): path.read_bytes()
        for path in market.rglob("*")
        if path.is_file()
    }
    assert after_wrong_key == before_wrong_key

    result = module.finalize(_finalize_args(submission_dir, manifest_before, private_path))
    assert result == 0
    published = market / "plugins" / "demo"
    assert (published / "package.manifest.json").read_bytes() == manifest_before
    assert (published / "package.manifest.maintainer.sig").is_file()
    assert (market / "authors" / "alice.yaml").is_file()
    assert (market / "catalog.json.sig").is_file()

    # A later release is stored beside, not over, the original signed bytes.
    update_package = tmp_path / "author-update" / "demo"
    update_package.mkdir(parents=True)
    (update_package / "plugin.py").write_text(
        "PLUGIN_METADATA={\n"
        "'name':'Demo','version':'1.1.0','description':'safe update',\n"
        "'plugin_types':['source'],'permissions':[],'license':'MIT',\n"
        "'execution_mode':'subprocess','dependencies':[]}\n"
        # B2-2 门 4：同上，更新包也必须认 source.seed。
        "def handle(operation, payload):\n"
        "    if operation == 'source.seed': return {'requests': [], 'updated': True}\n"
        "    return {'handled': False}\n",
        encoding="utf-8",
    )
    update_payload = build_plugin_submission(
        update_package,
        username="alice",
        password="pw",
        listing="# Demo 1.1\n",
    )
    for rel, content in update_payload.items():
        target = market / Path(*rel.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    update_submission_key = next(key for key in update_payload if key.endswith("submission.json"))
    update_submission = market / Path(*update_submission_key.split("/")).parent
    update_manifest = (update_submission / "package.manifest.json").read_bytes()

    assert module.finalize(_finalize_args(update_submission, update_manifest, private_path)) == 0
    assert (published / "package.manifest.json").read_bytes() == manifest_before
    versioned = published / "versions" / "1.1.0"
    assert (versioned / "package.manifest.json").read_bytes() == update_manifest
    catalog = json.loads((market / "catalog.json").read_text(encoding="utf-8"))
    assert catalog["plugins"][0]["version"] == "1.1.0"
    assert catalog["plugins"][0]["plugin_file"].endswith("versions/1.1.0/plugin.py")

    installed_root = tmp_path / "installed"
    installed = download_and_verify(
        "demo", str(market), installed_root, public.decode("utf-8")
    )
    assert "updated" in installed.read_text(encoding="utf-8")
    assert verify_installed(installed_root, "demo", public.decode("utf-8")) == (
        True,
        "verified-package",
    )
    with pytest.raises(ValueError, match="must increase monotonically"):
        module.finalize(_finalize_args(update_submission, update_manifest, private_path))
