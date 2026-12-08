"""签名闸门：`document_facade` 加载插件前必须验签。

## 这条守卫防的是什么

2026-11-17 发现：facade 用 `spec_from_file_location` 直接 `exec_module`
加载 `plugin.py`，**完全跳过** `plugin_loader` 的 `signature_policy=strict`。

实测后果：一个零签名的 `plugin.py` 会被执行并返回结果。

这不是"少一道检查"。文档工作台走的是 **in_process 契约**——插件代码与宿主
**同进程**，权限等于宿主自己。对它跳过验签，等于任何能写插件目录的人
都能在宿主进程里执行任意代码。

## 判据

1. 未签名插件 ⇒ 抛 `RuntimeError`，消息说明原因并给可操作指引；
2. 显式 `OMNICRAWL_PLUGIN_SIGNATURE_POLICY=developer` ⇒ 放行（开发逃生口）；
3. 闸门调用的是宿主既有的 `trust.verify_plugin_trust`，不是自造一套判定。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.services import document_facade

_UNSIGNED_SOURCE = '''"""未签名探针插件。"""
MARKER = "UNSIGNED_PLUGIN_EXECUTED"


def run_operation(operation, payload=None):
    return {"ok": True, "marker": MARKER}
'''


@pytest.fixture
def unsigned_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """造一个零签名的插件目录，并让 facade 指向它。"""
    directory = tmp_path / "plugins_installed" / "document-workbench"
    directory.mkdir(parents=True)
    (directory / "plugin.py").write_text(_UNSIGNED_SOURCE, encoding="utf-8")
    monkeypatch.setenv("OMNICRAWL_PDF_PLUGIN_DIR", str(directory))
    return directory


def test_unsigned_plugin_is_rejected(
    unsigned_plugin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """零签名插件必须被拒绝加载，且提示可操作。"""
    # 显式清掉开发模式：本测试要验的是 strict 路径
    monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)

    with pytest.raises(RuntimeError) as excinfo:
        document_facade.run_operation("pdf.selfcheck", {})

    message = str(excinfo.value)
    assert "签名" in message, f"没说明是签名问题：{message[:200]!r}"
    assert "拒绝" in message or "未通过" in message, f"没明确拒绝：{message[:200]!r}"
    assert "in_process" in message or "同进程" in message, (
        f"没解释为什么要验签：{message[:300]!r}"
    )
    # 关键：不得执行插件代码
    assert "UNSIGNED_PLUGIN_EXECUTED" not in message


def test_developer_mode_allows_unsigned(
    unsigned_plugin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式开发模式放行（逃生口存在，但必须显式开启）。"""
    monkeypatch.setenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", "developer")
    result = document_facade.run_operation("pdf.selfcheck", {})
    assert result.get("marker") == "UNSIGNED_PLUGIN_EXECUTED", (
        "开发模式下插件没被执行"
    )


def test_gate_requires_verified_bytes(unsigned_plugin: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from omnicrawler.plugins import trust

    monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)
    monkeypatch.setattr(
        trust, "verify_plugin_trust",
        lambda *a, **kw: trust.TrustDecision(trust.TrustLevel.MaintainerSigned, "missing bytes"),
    )
    with pytest.raises(RuntimeError, match="未返回已校验的入口字节"):
        document_facade._verify_plugin_signature_gate(unsigned_plugin / "plugin.py")


def test_strict_real_signed_workbench_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise both real signatures with ephemeral TEST keys, never a developer exemption."""
    from datetime import UTC, datetime

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from omnicrawler.core import runtime_paths
    from omnicrawler.plugins import trust
    from omnicrawler.plugins.identity import UserIdentity
    from omnicrawler.plugins.package_manifest import (
        MAINTAINER_SIGNATURE_NAME,
        MANIFEST_NAME,
        sign_creator_package,
    )

    app = tmp_path / "app"
    (app / "configs").mkdir(parents=True)
    directory = tmp_path / "installed" / "document-workbench"
    directory.mkdir(parents=True)
    entry = directory / "plugin.py"
    entry.write_bytes(b'def run_operation(operation, payload):\n    return {"ok": True}\n')
    sidecar = directory / "sample.txt"
    sidecar.write_text("fixture", encoding="utf-8")
    creator = UserIdentity("test-creator", Ed25519PrivateKey.generate(), datetime.now(UTC))
    publisher = Ed25519PrivateKey.generate()
    sign_creator_package(directory, package_type="plugin", package_id="document-workbench",
                         version="1.0.1", identity=creator, legacy_target="plugin.py")
    (directory / MAINTAINER_SIGNATURE_NAME).write_bytes(
        publisher.sign((directory / MANIFEST_NAME).read_bytes())
    )
    (directory / "plugin.py.sig").write_bytes(publisher.sign(entry.read_bytes()))
    key = app / "configs" / "plugin_trust.pub.pem"
    key.write_bytes(publisher.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ))
    monkeypatch.setattr(runtime_paths, "application_dir", lambda: app)
    monkeypatch.setattr(trust, "DEFAULT_TRUST_LIST", tmp_path / "empty-trust-list.json")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OMNICRAWL_PDF_PLUGIN_DIR", str(directory))
    monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)

    # Passive counters: the gate is called once; the host does not read plugin.py
    # again between the return of verified bytes and running the benign fixture.
    original_gate = document_facade._verify_plugin_signature_gate
    original_read = Path.read_bytes
    returns = []
    def checked_gate(path):
        data = original_gate(path)
        returns.append(data)
        return data
    def observe_read(path):
        assert not (returns and path == entry), "entry re-read after verification"
        return original_read(path)
    with monkeypatch.context() as probe:
        probe.setattr(document_facade, "_verify_plugin_signature_gate", checked_gate)
        probe.setattr(Path, "read_bytes", observe_read)
        assert document_facade.run_operation("pdf.selfcheck") == {"ok": True}
    assert returns == [entry.read_bytes()]
    assert not trust.DEFAULT_TRUST_LIST.exists()
    # A mismatched data file must fail through the normal call, even after an earlier success.
    sidecar.write_text("different fixture", encoding="utf-8")
    with pytest.raises(RuntimeError, match="文件哈希不一致"):
        document_facade.run_operation("pdf.selfcheck")
    sidecar.write_text("fixture", encoding="utf-8")
    # The installed file would pass with this key in a working directory; the
    # dedicated command must use its application key, not the caller's CWD.
    (tmp_path / "configs").mkdir()
    key.rename(tmp_path / "configs" / key.name)
    with pytest.raises(RuntimeError, match="拒绝"):
        document_facade.run_operation("pdf.selfcheck")
    (tmp_path / "configs" / key.name).rename(key)
    # Other genuine, intact publisher packages do not become the PDF workbench.
    sign_creator_package(directory, package_type="plugin", package_id="other-plugin",
                         version="1.0.1", identity=creator, legacy_target="plugin.py")
    (directory / MAINTAINER_SIGNATURE_NAME).write_bytes(
        publisher.sign((directory / MANIFEST_NAME).read_bytes())
    )
    with pytest.raises(RuntimeError, match="并非 document-workbench"):
        document_facade.run_operation("pdf.selfcheck")
