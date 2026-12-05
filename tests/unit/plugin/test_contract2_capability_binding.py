"""契约 2 能力绑定 + 依赖根的守卫（每条都能反向断言：装回缺口必须红）。

覆盖：
- 声明 network:scoped 的契约 2 插件**能**成功 fetch 一次（fake client，不真出网）；
- 未声明 network:scoped 的插件拿到 network.fetch 必须 E_PERMISSION；
- 声明的 secrets 白名单之外的键必须 E_PERMISSION；
- 依赖根逃逸（`..` / 解析后落在允许 base 之外）必须被拒；
- 缺依赖必须拒载而不是 warning。

★ 每条守卫的「装回缺口」写法写在 docstring 里，配合
  `tools/qa/reverse_assert.py --file <源文件> --find <原文> --replace <缺口> --test <本文件>`。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from omnicrawler.plugins.plugin_broker import CapabilityBroker, CapabilityError
from omnicrawler.plugins.plugin_contracts import PluginMetadata, _normalize_schema_fields
from omnicrawler.plugins.plugin_dep_roots import resolve_dependency_roots

pytestmark = pytest.mark.plugin_contract


def _make_broker(**overrides) -> CapabilityBroker:
    kwargs = {"permissions": set(), "system_info": {"version": "t"}}
    kwargs.update(overrides)
    return CapabilityBroker(**kwargs)


class _FakeNetworkClient:
    """只实现 broker 需要的 fetch 表面；不真出网。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def fetch(self, url, method="GET", headers=None):
        from omnicrawler.core.models import CrawlRequest, FetchResult

        self.calls.append(url)
        return FetchResult(
            request=CrawlRequest(url=url),
            final_url=url,
            status=200,
            headers={"content-type": "text/plain"},
            body=b"ok",
            elapsed_seconds=0.01,
        )


# ── ① 声明 network:scoped ⇒ 能 fetch ────────────────────────────────────


def test_declared_network_scoped_can_fetch_once() -> None:
    """声明 network:scoped 且带 domains ⇒ network.fetch 成功一次。

    反向断言（装回缺口 ⇒ 红）：
      --file src/omnicrawler/plugins/plugin_loader.py
      --find 'if "network:scoped" in declared_permissions and static_meta is not None and static_meta.domains:'
      --replace 'if False:'
    """
    client = _FakeNetworkClient()
    broker = _make_broker(
        permissions={"network:scoped"},
        network_client=client,
        plugin_id="net-ok",
    )
    result = broker.dispatch("network.fetch", {"url": "https://api.example.com/x"})

    assert result["status"] == 200
    assert client.calls == ["https://api.example.com/x"]


# ── ② 未声明 network:scoped ⇒ E_PERMISSION ─────────────────────────────


def test_undeclared_network_is_rejected() -> None:
    """未声明 network:scoped ⇒ E_PERMISSION（即使宿主侧有 client 也不给）。

    反向断言：把 `required not in self._permissions` 改成 `False` ⇒ 本条红。
    """
    broker = _make_broker(permissions=set(), network_client=_FakeNetworkClient())
    with pytest.raises(CapabilityError) as exc_info:
        broker.dispatch("network.fetch", {"url": "https://api.example.com/x"})
    assert exc_info.value.code == "E_PERMISSION"


def test_declared_network_without_client_is_rejected() -> None:
    """声明了但宿主没给 client（未声明 domains）⇒ 仍然是 E_PERMISSION，不是放行。"""
    broker = _make_broker(permissions={"network:scoped"}, network_client=None)
    with pytest.raises(CapabilityError) as exc_info:
        broker.dispatch("network.fetch", {"url": "https://api.example.com/x"})
    assert exc_info.value.code == "E_PERMISSION"


# ── ③ secrets 白名单之外 ⇒ E_PERMISSION ────────────────────────────────


def test_secret_outside_manifest_allowlist_is_rejected() -> None:
    """声明的 secrets 白名单之外的键 ⇒ E_PERMISSION。

    反向断言：把 `if ref not in self._secrets_allowlist:` 改成 `if False:` ⇒ 本条红。
    """
    broker = _make_broker(
        permissions={"secrets:read"},
        secrets_allowlist=("declared_key",),
        secret_resolver=lambda ref: "value",
        plugin_id="sec",
    )
    with pytest.raises(CapabilityError) as exc_info:
        broker.dispatch("secrets.get", {"ref": "other_key"})
    assert exc_info.value.code == "E_PERMISSION"


def test_manifest_secrets_field_is_normalized_and_validated() -> None:
    """manifest 的 secrets 字段必须真的进 PluginMetadata，且非法引用名被拒。

    反向断言：删掉 plugin_contracts.py 里 `secrets=secrets,` 这一行 ⇒ 本条红
    （字段恒为空 ⇒ 白名单恒空 ⇒ secrets.get 永远 E_PERMISSION）。
    """
    meta = _normalize_schema_fields(
        PluginMetadata(name="p", secrets=["api_key"]), Path("plugin.py")
    )
    assert meta.secrets == ("api_key",)

    for bad in ("../etc/passwd", "a/b", "a\\b", "x\u0000y", "..", ".hidden"):
        with pytest.raises(ValueError):
            _normalize_schema_fields(
                PluginMetadata(name="p", secrets=[bad]), Path("plugin.py")
            )


# ── ④ 依赖根逃逸必须被拒 ──────────────────────────────────────────────


def test_dependency_name_with_parent_traversal_is_rejected() -> None:
    """依赖名带 `..` / `/` ⇒ 连探测都不做，直接判 rejected（不静默降级）。

    反向断言：把 plugin_dep_roots.py 的
    `if not candidates:` 改成 `if False:` ⇒ 本条红（`..` 会被拿去 find_spec）。
    """
    result = resolve_dependency_roots([{"name": ".."}])
    assert not result.ok
    assert ".." in result.rejected
    assert result.missing == ()


def test_dependency_root_escaping_allowed_bases_is_rejected(tmp_path: Path) -> None:
    """包目录解析后落在允许 base 之外 ⇒ rejected（拒绝符号链接逃逸）。

    反向断言：把 plugin_dep_roots.py 的
    `or not _within(resolved_entry, base_roots) or not _within(root, base_roots)`
    整段条件去掉 ⇒ 本条红。
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    allowed = tmp_path / "allowed"
    allowed.mkdir()

    spec = SimpleNamespace(
        submodule_search_locations=[str(outside)],
        origin=str(outside / "__init__.py"),
    )
    result = resolve_dependency_roots(
        [{"name": "evil"}],
        bases=(allowed.resolve(),),
        finder=lambda name: spec,
    )
    assert not result.ok
    assert result.rejected == ("evil",)
    assert result.roots == ()


def test_dependency_root_inside_allowed_base_is_accepted(tmp_path: Path) -> None:
    """正向：解析后落在允许 base 之内的包目录被接受，且返回的是**父目录**。"""
    allowed = tmp_path / "site-packages"
    package = allowed / "good_pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")

    spec = SimpleNamespace(
        submodule_search_locations=[str(package)],
        origin=str(package / "__init__.py"),
    )
    result = resolve_dependency_roots(
        [{"name": "good_pkg"}],
        bases=(allowed.resolve(),),
        finder=lambda name: spec,
    )
    assert result.ok
    assert result.roots == (allowed.resolve(),)


# ── ⑤ 缺依赖必须拒载（不是 warning）──────────────────────────────────


def test_missing_dependency_is_not_ok() -> None:
    """找不到的依赖进 missing ⇒ ok 为假 ⇒ 加载器必须拒载。

    反向断言：把 plugin_dep_roots.py 的 `missing.append(name)` 改成 `pass`
    ⇒ 本条红（缺口被静默吞掉）。
    """
    result = resolve_dependency_roots(
        [{"name": "omnicrawler_dep_that_does_not_exist_anywhere"}],
        finder=lambda name: None,
    )
    assert not result.ok
    assert result.missing == ("omnicrawler_dep_that_does_not_exist_anywhere",)
    assert "未安装" in result.reason()


def test_loader_rejects_plugin_with_missing_dependency(tmp_path: Path) -> None:
    """端到端：声明了装不上的依赖的契约 2 插件**加载期失败关闭**。

    反向断言：把 plugin_loader.py 的 `if not dep_roots.ok:` 改成 `if False:`
    ⇒ 本条红（退回「warning 后照常加载」）。
    """
    from omnicrawler.plugins.plugins import (
        SIGNATURE_POLICY_DEVELOPER,
        Registry,
        load_local_plugins,
    )

    plugin_dir = tmp_path / "plugins" / "dep_missing"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.py").write_text(
        "PLUGIN_METADATA = {'name': 'dep_missing', 'version': '1.0', "
        "'execution_mode': 'subprocess', 'plugin_types': ['source'], "
        "'permissions': [], "
        "'dependencies': [{'name': 'omnicrawler_dep_that_does_not_exist_anywhere'}]}\n"
        "def handle(operation, payload):\n"
        "    return {}\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="依赖"):
        load_local_plugins(
            Registry(),
            ["plugins/"],
            tmp_path,
            signature_policy=SIGNATURE_POLICY_DEVELOPER,
            fail_open=False,
        )


def test_no_declared_dependencies_is_ok() -> None:
    """未声明依赖是正常形态：空集合**不**判红。"""
    assert resolve_dependency_roots([]).ok
    assert resolve_dependency_roots(()).ok


# ── ⑥ 审计不可静默 ────────────────────────────────────────────────────


def test_missing_audit_hook_warns_instead_of_silent(caplog) -> None:
    """audit_hook 为 None ⇒ 至少 warning 一次（每会话一次），不再静默。

    反向断言：把 plugin_broker.py 的 `self._warn_audit_missing_once()` 改回 `return`
    ⇒ 本条红。
    """
    import logging

    broker = _make_broker(plugin_id="no-audit")
    with caplog.at_level(logging.WARNING):
        broker.dispatch("system.info", {})
        broker.dispatch("system.info", {})

    warnings = [r for r in caplog.records if "未审计" in r.getMessage()]
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]


# ── ⑦ secrets 值不落日志 ──────────────────────────────────────────────


def test_secret_value_never_reaches_audit_details() -> None:
    """secrets.get 的审计 details 只含 ref，不含明文。"""
    events: list[tuple[str, dict]] = []
    broker = _make_broker(
        permissions={"secrets:read"},
        secrets_allowlist=("api_key",),
        secret_resolver=lambda ref: "SUPER-SECRET-VALUE",
        audit_hook=lambda action, details: events.append((action, details)),
        plugin_id="sec-audit",
    )
    broker.dispatch("secrets.get", {"ref": "api_key"})

    assert "SUPER-SECRET-VALUE" not in str(events)


# ── ⑧ egress 不可绕过 ─────────────────────────────────────────────────


def test_network_fetch_only_goes_through_injected_client() -> None:
    """插件没有直连 socket 的路径：fetch 只经宿主注入的 client（且计入配额）。

    这条钉住不变式：broker 不自建连接，network_client 缺席即 E_PERMISSION。
    """
    from omnicrawler.plugins.plugin_quota import DailyNetworkQuota

    client = _FakeNetworkClient()
    quota = DailyNetworkQuota({"p": {"requests": 1}})
    broker = _make_broker(
        permissions={"network:scoped"},
        network_client=client,
        daily_quota=quota,
        plugin_id="p",
    )
    broker.dispatch("network.fetch", {"url": "https://api.example.com/1"})
    with pytest.raises(CapabilityError) as exc_info:
        broker.dispatch("network.fetch", {"url": "https://api.example.com/2"})
    assert exc_info.value.code == "E_QUOTA"
    # 配额拦下后**没有**第二次真实请求出去
    assert client.calls == ["https://api.example.com/1"]


def test_loader_binds_declared_capabilities_and_audit_to_subprocess(tmp_path, monkeypatch, caplog):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from omnicrawler.core.config import AppConfig
    from omnicrawler.plugins import plugin_subprocess_adapter
    from omnicrawler.plugins.plugin_runtime import PluginNetworkClient
    from omnicrawler.plugins.plugins import SIGNATURE_POLICY_DEVELOPER, Registry, load_local_plugins
    from omnicrawler.sdk.data import DatasetReader
    from omnicrawler.security.egress import EgressBroker

    package = tmp_path / "plugins" / "bindings"
    package.mkdir(parents=True)
    permissions = ("network:scoped", "secrets:read", "artifacts:read")
    metadata = {
        "name": "bindings",
        "version": "1.0.0",
        "execution_mode": "subprocess",
        "plugin_types": ["processor", "transformer", "exporter", "hook", "resource_provider", "view"],
        "permissions": list(permissions),
        "domains": ["api.example.com"],
        "secrets": ["model_key"],
        "resource_limits": {"maximum_requests": 8},
    }
    (package / "plugin.py").write_text(
        f"PLUGIN_METADATA = {metadata!r}\n"
        "def handle(operation, payload):\n"
        "    return {}\n",
        encoding="utf-8",
    )
    raw_config = {
        "project": {"name": "fixture", "workspace": str(tmp_path)},
        "plugins": {"network_daily_quota": {"bindings": {"requests": 10}}},
        "egress": {"maximum_requests": 3},
    }
    config = AppConfig(tmp_path / "task.yaml", tmp_path, raw_config, tmp_path, ())
    egress = EgressBroker(config)
    audit = Mock()
    host = SimpleNamespace(close=Mock(), _state_store=None, _run_id="")
    binding = Mock(return_value=host)
    monkeypatch.setattr(plugin_subprocess_adapter, "_SubprocessSessionHost", binding)
    get_secret = Mock(return_value="synthetic-fixture")
    monkeypatch.setattr("omnicrawler.core.credentials.get_secret", get_secret)

    registry = Registry()
    load_local_plugins(
        registry, ["plugins/"], tmp_path, approved_permissions=permissions,
        signature_policy=SIGNATURE_POLICY_DEVELOPER, config=config, egress=egress,
    )
    captured = binding.call_args.kwargs
    assert isinstance(captured["network_client"], PluginNetworkClient)
    assert captured["network_client"].egress is egress
    capability = captured["network_client"].capability
    assert capability.subject == "bindings"
    assert capability.domains == ("api.example.com",)
    assert capability.purposes == ("plugin",)
    assert capability.maximum_requests == 3
    assert isinstance(captured["dataset_reader"], DatasetReader)
    assert captured["daily_quota"] is not None
    assert captured["secrets_allowlist"] == ("model_key",)
    assert captured["secret_resolver"]("model_key") == "synthetic-fixture"
    get_secret.side_effect = OSError("fixture keyring unavailable")
    assert captured["secret_resolver"]("model_key") is None

    captured["audit_hook"]("fixture.event", {})
    assert any("宿主未绑定 StateStore" in record.message for record in caplog.records)
    host._state_store = SimpleNamespace(add_audit_event=audit)
    captured["audit_hook"]("fixture.event", {"record": "r1"})
    audit.assert_called_once_with(
        "fixture.event", run_id=None, actor="plugin:bindings", details={"record": "r1"},
    )
    audit.side_effect = OSError("fixture audit unavailable")
    captured["audit_hook"]("fixture.event", {})
    assert any("插件审计写入失败" in record.message for record in caplog.records)
    assert "bindings" in registry.processors
    assert "bindings" in registry.transformers
    assert "bindings" in registry.exporters
    assert "bindings" in registry.declarative_views

    with pytest.raises(RuntimeError, match="没有 Egress Broker"):
        load_local_plugins(
            Registry(), ["plugins/"], tmp_path, approved_permissions=permissions,
            signature_policy=SIGNATURE_POLICY_DEVELOPER, config=config,
        )
