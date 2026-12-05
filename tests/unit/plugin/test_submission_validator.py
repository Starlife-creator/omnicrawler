from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from .conftest import MARKET_TOOLS

pytest.importorskip("cryptography")
if MARKET_TOOLS is None:
    pytest.skip("OmniCrawler-market 未 clone，跳过跨仓投稿验证", allow_module_level=True)
assert MARKET_TOOLS is not None

from omnicrawler.plugins.identity import IdentityStore
from omnicrawler.plugins.plugin_packaging import build_plugin_submission

#: B2-2：宿主按 plugin_types 会发的操作名（与市场侧门 4 同判据）。
#: fixture 必须按声明的类型生成真实分支，否则门 4 判「提不出任何操作字面量」。
_HOST_OPERATIONS: dict[str, tuple[str, ...]] = {
    "source": ("source.seed",),
    "fetcher": ("fetcher.fetch",),
    "processor": ("processor.process",),
    "parser": ("parser.process",),
    "extractor": ("extractor.process",),
    "auth_provider": ("auth.prepare",),
    "transformer": ("transformer.transform",),
    "exporter": ("exporter.export",),
    "hook": ("hook.before_run",),
    "resource_provider": ("resource.inventory",),
    "view": ("view.describe",),
}


def _payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    plugin_types: list[str] | None = None,
    permissions: list[str] | None = None,
) -> dict[str, bytes]:
    monkeypatch.setattr("omnicrawler.plugins.trust.DEFAULT_TRUST_LIST", tmp_path / "trusted.json")
    monkeypatch.setenv("OMNICRAWL_SECRET_STORE_PATH", str(tmp_path / "secrets.bin"))
    monkeypatch.setenv("OMNICRAWL_KEYRING_DISABLE", "1")
    monkeypatch.setenv("OMNICRAWL_MASTER_PASSWORD", "test-master-key")
    identity = IdentityStore().create("alice", "pw")
    assert identity.key_fingerprint
    package = tmp_path / "demo"
    package.mkdir()
    types_field = "" if plugin_types is None else f",'plugin_types':{plugin_types!r}"
    permissions_field = "" if permissions is None else f",'permissions':{permissions!r}"
    # B2-2：门 4 要求 handle() 认宿主按 plugin_types 会发的操作名。
    # 这里按声明的类型生成**真实**分支，而不是 return {} 桩 ——
    # 桩在门 4 下会被判「提不出任何可接受的操作字面量（纯动态分发）」而拒。
    branch_lines = "".join(
        f'    if operation == {op!r}: return {{"handled": True}}\n'
        for op in sorted(
            {
                host_op
                for plugin_type in (plugin_types or [])
                for host_op in _HOST_OPERATIONS.get(str(plugin_type), ())
            }
        )
    )
    (package / "plugin.py").write_text(
        # 门 3 要 dependencies 必填（零依赖显式 []）；市场校验器缺了它会硬拒投稿
        "PLUGIN_METADATA={'name':'demo','version':'1.0.0','description':'d','license':'MIT',"
        "'dependencies':[]"
        + types_field
        + permissions_field
        + "}\n"
        "def handle(operation, payload):\n"
        + branch_lines
        + "    return {'handled': False}\n",
        encoding="utf-8",
    )
    return build_plugin_submission(
        package, username="alice", password="pw", listing="# Demo\n"
    )


def _write(registry: Path, files: dict[str, bytes]) -> None:
    for rel, content in files.items():
        target = registry / Path(*rel.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def test_market_submission_validator_accepts_gui_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = tmp_path / "market"
    _write(registry, _payload(tmp_path, monkeypatch))
    script = MARKET_TOOLS / "validate_submission.py"
    result = subprocess.run(
        [sys.executable, str(script), "--registry", str(registry)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_market_submission_validator_rejects_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = tmp_path / "market"
    files = _payload(tmp_path, monkeypatch)
    plugin_key = next(key for key in files if key.endswith("/plugin.py"))
    files[plugin_key] += b"\n# changed"
    _write(registry, files)
    script = MARKET_TOOLS / "validate_submission.py"
    result = subprocess.run(
        [sys.executable, str(script), "--registry", str(registry)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert result.returncode == 1
    assert "哈希不一致" in result.stdout


def test_market_submission_validator_rejects_native_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = tmp_path / "market"
    _write(registry, _payload(tmp_path, monkeypatch, plugin_types=["ui"]))
    script = MARKET_TOOLS / "validate_submission.py"
    result = subprocess.run(
        [sys.executable, str(script), "--registry", str(registry)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert result.returncode == 1
    assert "native ui plugins are local-only" in result.stdout


def test_market_submission_validator_accepts_declarative_view_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = tmp_path / "market"
    _write(
        registry,
        _payload(
            tmp_path,
            monkeypatch,
            plugin_types=["resource_provider", "view"],
            permissions=["resources:read", "surfaces:background", "render:local"],
        ),
    )
    result = subprocess.run(
        [sys.executable, str(MARKET_TOOLS / "validate_submission.py"), "--registry", str(registry)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
