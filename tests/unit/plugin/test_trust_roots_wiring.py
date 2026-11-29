"""``plugins.trust_roots`` 必须真的参与验签（配置键接线守卫）。

## 接线前的状态

``plugins.trust_roots`` 在 ``config_defaults`` 里声明为
「额外信任根公钥列表（企业私有市场/自建根场景）」，但在 **``src/`` 里零读取点** ——
用户按注释配了自建根，验签仍然只认 ``trust_public_key` 那一把。

## 语义（必须钉住，否则接线会接错）

- **并集**而不是替换：主信任根始终参与评估，额外根只**增加**可被信任的维护者；
- 额外根**加载失败逐条跳过并告警**，不像主根那样把整个维护者层级判为不可用
  （主根失败 = 市场不可用；额外根失败 = 某个自建源不可用）。

## 为什么用真实签名而不是 mock

这条判据的全部价值在于「``plugin.py.sig`` 能用**另一把钥匙**验过」。
mock 掉 ``_verify_sig_file``` 就变成测「参数有没有传」，而不是「验签路径通不通」。
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from cryptography.hazmat.primitives.serialization import (  # noqa: E402
    Encoding,
    PublicFormat,
)

from omnicrawler.plugins.trust import TrustedUserList, TrustLevel, verify_plugin_trust  # noqa: E402

_PLUGIN_SOURCE = b"PLUGIN_METADATA = {'name': 'rooted', 'version': '1.0'}\n"


def _plugin_dir(tmp_path: Path, *, signer: Ed25519PrivateKey | None) -> Path:
    plugin = tmp_path / "plugins" / "rooted"
    plugin.mkdir(parents=True)
    (plugin / "plugin.py").write_bytes(_PLUGIN_SOURCE)
    if signer is not None:
        (plugin / "plugin.py.sig").write_bytes(signer.sign(_PLUGIN_SOURCE))
    return plugin


def _pem(key: Ed25519PrivateKey) -> str:
    public = key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    return public.decode("ascii")


def test_extra_root_is_evaluated_when_main_root_absent(tmp_path: Path) -> None:
    """主根为空 + 额外根能验证 ⇒ 仍判 MaintainerSigned（并集语义）。"""
    enterprise = Ed25519PrivateKey.generate()
    plugin = _plugin_dir(tmp_path, signer=enterprise)

    decision = verify_plugin_trust(
        plugin,
        "",  # 没有主信任根
        TrustedUserList(),
        plugin_bytes=_PLUGIN_SOURCE,
        extra_trust_sources=(_pem(enterprise),),
    )
    assert decision.level is TrustLevel.MaintainerSigned, decision.reason
    assert "额外信任根" in decision.reason


def test_extra_root_does_not_override_main_root(tmp_path: Path) -> None:
    """主根仍然生效：用主根签的插件不因额外根存在而降级。"""
    main = Ed25519PrivateKey.generate()
    enterprise = Ed25519PrivateKey.generate()
    plugin = _plugin_dir(tmp_path, signer=main)

    decision = verify_plugin_trust(
        plugin,
        _pem(main),
        TrustedUserList(),
        plugin_bytes=_PLUGIN_SOURCE,
        extra_trust_sources=(_pem(enterprise),),
    )
    assert decision.level is TrustLevel.MaintainerSigned
    assert "额外信任根" not in decision.reason, "主根命中时不该走到额外根分支"


def test_unrelated_extra_root_does_not_trust_anything(tmp_path: Path) -> None:
    """反向保护：额外根不是「万能放行」—— 签名者不在任何根里就必须不通过。"""
    signer = Ed25519PrivateKey.generate()
    stranger = Ed25519PrivateKey.generate()
    plugin = _plugin_dir(tmp_path, signer=signer)

    decision = verify_plugin_trust(
        plugin,
        "",
        TrustedUserList(),
        plugin_bytes=_PLUGIN_SOURCE,
        extra_trust_sources=(_pem(stranger),),
    )
    assert decision.level is not TrustLevel.MaintainerSigned, decision.reason


def test_broken_extra_root_is_skipped_not_fatal(tmp_path: Path) -> None:
    """额外根解析失败只跳过并告警 —— 不能拖垮主根签名的插件。"""
    main = Ed25519PrivateKey.generate()
    plugin = _plugin_dir(tmp_path, signer=main)

    decision = verify_plugin_trust(
        plugin,
        _pem(main),
        TrustedUserList(),
        plugin_bytes=_PLUGIN_SOURCE,
        extra_trust_sources=("-----BEGIN PUBLIC KEY-----\nnot-a-key\n-----END PUBLIC KEY-----",),
    )
    assert decision.level is TrustLevel.MaintainerSigned
