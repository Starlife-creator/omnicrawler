"""B2-2：宿主对「插件没有处理这个操作」必须抛 E_CONTRACT，而不是当成功。

## 为什么这条守卫是必须的

宿主按 manifest 的 ``plugin_types`` 只发**固定**操作名，而插件的 ``handle()``
可能根本不认这个操作名。此前宿主对未知操作**不判错**：插件把操作名原样回显、
或返回 ``{}``，宿主一律当成功 —— processor 侧 ``response.get("records", [])``
得空列表、source 侧得**零种子**。症状是「一条记录都没抽到」「导出器没产出」，
看起来像站点没数据，而根因是接线断了。

## 判据（窄，宁可漏判不可误判）

判为**未处理**（必须抛 ``E_CONTRACT``）：
- ``{"operation": <本次操作名>}`` 回显
- ``{"handled": False}``
- ``{"error": "unsupported_operation"}`` / ``{"error": {"code": "unsupported_operation"}}``
- ``{}`` 空 dict（除 transformer / hook 两条豁免通道）

判为**已处理**（必须放行）：
- ``{"records": [], "requests": []}`` —— **合法空结果**，页面真的没数据
- 任何含契约载荷键的响应

## 两条豁免（实测，否则会打断正在工作的插件）

- ``transformer.transform`` 返回空对象是**契约明文**的「保持原记录」
  （docs/PLUGIN_CONTRACT.md:193）
- ``hook.<event>``：宿主对全部 10 个事件各注册一次回调，插件只订阅其中几个，
  所以「这个事件我不发表意见」是正常的
"""
from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.plugins.plugin_subprocess_adapter import (
    CONTRACT2_HOOK_EVENTS,
    HOST_OPERATION_BY_PLUGIN_TYPE,
    SubprocessExporterAdapter,
    SubprocessHookAdapter,
    SubprocessProcessorAdapter,
    SubprocessSourceAdapter,
    SubprocessTransformerAdapter,
    _looks_unhandled,
    _require_handled,
    _SubprocessSessionHost,
)

# ---------------------------------------------------------------------------
# 判据本身：四种形态 + 合法空结果
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "response",
    [
        pytest.param({"operation": "source.seed"}, id="echo-operation"),
        pytest.param({"operation": None}, id="echo-operation-none"),
        pytest.param({"handled": False}, id="handled-false"),
        pytest.param({"error": "unsupported_operation"}, id="error-string"),
        pytest.param({"error": {"code": "unsupported_operation"}}, id="error-dict"),
        pytest.param({"error": {"code": " unsupported_operation "}}, id="error-dict-padded"),
        pytest.param({}, id="empty-dict"),
    ],
)
def test_unhandled_shapes_are_detected(response: dict) -> None:
    """回显 / handled:False / unsupported_operation / 空 dict ⇒ 未处理。"""
    assert _looks_unhandled("source.seed", response) is True


@pytest.mark.parametrize(
    "response",
    [
        # ★ 合法空结果：页面真的没数据，绝不能判成未处理。
        pytest.param({"records": [], "requests": []}, id="legit-empty-records"),
        pytest.param({"requests": []}, id="legit-empty-requests"),
        pytest.param({"records": [], "requests": [], "artifact_path": None}, id="legit-empty-full"),
        pytest.param({"record": None, "data": None}, id="transformer-null"),
        pytest.param({"request": None}, id="auth-null"),
        pytest.param({"view": {"view_id": "x"}}, id="view"),
        # 业务字段里恰好叫 operation 但值不是本次操作名 ⇒ 不算回显
        pytest.param({"operation": "something-else", "records": []}, id="operation-other-value"),
        pytest.param({"handled": True}, id="handled-true"),
        pytest.param({"error": "some_other_error", "records": []}, id="other-error"),
    ],
)
def test_legitimate_responses_are_not_flagged(response: dict) -> None:
    """合法空结果与真实载荷 ⇒ 已处理，绝不能误判。"""
    assert _looks_unhandled("source.seed", response) is False


def test_empty_dict_is_exempt_on_transformer_and_hook_only() -> None:
    """两条豁免通道：transformer 的「保持原记录」与 hook 的「事件订阅可选」。"""
    # transformer：空对象是契约明文承诺（docs/PLUGIN_CONTRACT.md:193）
    assert _looks_unhandled("transformer.transform", {}) is False
    # hook：宿主对 10 个事件都发，插件只订阅其中几个
    for event in CONTRACT2_HOOK_EVENTS:
        assert _looks_unhandled(f"hook.{event}", {}) is False
    # 其它通道不豁免
    for operation in ("source.seed", "fetcher.fetch", "processor.process", "exporter.export"):
        assert _looks_unhandled(operation, {}) is True, operation


def test_explicit_unhandled_still_fails_on_exempt_channels() -> None:
    """豁免只针对空 dict —— 显式声明未处理在 hook/transformer 上照样判红。"""
    assert _looks_unhandled("hook.after_run", {"operation": "hook.after_run"}) is True
    assert _looks_unhandled("hook.after_run", {"handled": False}) is True
    assert _looks_unhandled("transformer.transform", {"error": "unsupported_operation"}) is True


def test_require_handled_raises_e_contract_with_actionable_message() -> None:
    """未处理必须抛 E_CONTRACT，且信息要能指导修哪一边。"""
    with pytest.raises(RuntimeError) as excinfo:
        _require_handled("source.seed", {"operation": "source.seed"})
    message = str(excinfo.value)
    assert message.startswith("E_CONTRACT:"), message
    assert "source.seed" in message
    assert "plugin_types" in message, "错误信息必须点明根因（manifest 与 handle 对不上）"


def test_require_handled_passes_through_legitimate_empty_result() -> None:
    """合法空结果必须原样返回，不抛。"""
    response = {"records": [], "requests": []}
    assert _require_handled("processor.process", response) is response


# ---------------------------------------------------------------------------
# 端到端：真实子进程会话
# ---------------------------------------------------------------------------


def _write_plugin(tmp_path: Path, body: str, name: str = "c2_unhandled") -> Path:
    (tmp_path / f"{name}.py").write_text(textwrap.dedent(body), encoding="utf-8")
    return tmp_path


def test_source_adapter_raises_when_plugin_echoes_operation(tmp_path: Path) -> None:
    """source 通道的静默零种子：回显操作名必须变成 E_CONTRACT。"""
    _write_plugin(
        tmp_path,
        """
        def handle(operation, payload):
            return {"operation": operation}
        """,
    )
    host = _SubprocessSessionHost(tmp_path, "c2_unhandled", permissions=set(), timeout_seconds=15)
    try:
        with pytest.raises(RuntimeError, match="E_CONTRACT"):
            SubprocessSourceAdapter(host).seed()
    finally:
        host.close()


def test_source_adapter_accepts_legitimate_zero_seeds(tmp_path: Path) -> None:
    """插件真的没有种子可发 ⇒ 空 requests 合法，不抛。"""
    _write_plugin(
        tmp_path,
        """
        def handle(operation, payload):
            return {"requests": []}
        """,
    )
    host = _SubprocessSessionHost(tmp_path, "c2_unhandled", permissions=set(), timeout_seconds=15)
    try:
        assert SubprocessSourceAdapter(host).seed() == []
    finally:
        host.close()


def _fetch_result() -> FetchResult:
    request = CrawlRequest("https://example.com/")
    return FetchResult(
        request=request,
        final_url=request.url,
        status=200,
        headers={},
        body=b"<html></html>",
        elapsed_seconds=0.0,
    )


def test_processor_adapter_raises_on_echo(tmp_path: Path) -> None:
    """processor 通道的静默空 records：回显必须变成 E_CONTRACT。"""
    _write_plugin(
        tmp_path,
        """
        def handle(operation, payload):
            return {"operation": operation}
        """,
    )
    host = _SubprocessSessionHost(tmp_path, "c2_unhandled", permissions=set(), timeout_seconds=15)
    try:
        with pytest.raises(RuntimeError, match="E_CONTRACT"):
            SubprocessProcessorAdapter(host).process(_fetch_result())
    finally:
        host.close()


def test_processor_adapter_accepts_legitimate_empty_records(tmp_path: Path) -> None:
    """页面真的没数据 ⇒ records/requests 都空是合法的，绝不能判红。"""
    _write_plugin(
        tmp_path,
        """
        def handle(operation, payload):
            return {"records": [], "requests": []}
        """,
    )
    host = _SubprocessSessionHost(tmp_path, "c2_unhandled", permissions=set(), timeout_seconds=15)
    try:
        outcome = SubprocessProcessorAdapter(host).process(_fetch_result())
        assert outcome.records == []
        assert outcome.requests == []
    finally:
        host.close()


def test_exporter_adapter_raises_on_empty_dict(tmp_path: Path) -> None:
    """chronicle-capsule 形态（不匹配就 return {}）⇒ exporter 通道判红。"""
    _write_plugin(
        tmp_path,
        """
        def handle(operation, payload):
            return {}
        """,
    )
    host = _SubprocessSessionHost(tmp_path, "c2_unhandled", permissions=set(), timeout_seconds=15)
    try:
        with pytest.raises(RuntimeError, match="E_CONTRACT"):
            SubprocessExporterAdapter(host)(None, object(), "run-1", {})
    finally:
        host.close()


def test_hook_adapter_tolerates_empty_dict_but_not_echo(tmp_path: Path) -> None:
    """hook 通道：空 dict 放行（事件订阅可选），回显仍判红。"""
    _write_plugin(
        tmp_path,
        """
        def handle(operation, payload):
            if operation == "hook.after_run":
                return {}
            return {"operation": operation}
        """,
    )
    host = _SubprocessSessionHost(tmp_path, "c2_unhandled", permissions=set(), timeout_seconds=15)
    try:
        hook = SubprocessHookAdapter(host)
        # 插件对 after_run 不发表意见 ⇒ 合法
        assert hook.callback("after_run")(run_id="run-1") == {}
        # 其它事件被回显 ⇒ 判红（notify-webhook 形态）
        with pytest.raises(RuntimeError, match="E_CONTRACT"):
            hook.callback("before_fetch")(run_id="run-1")
    finally:
        host.close()


def test_transformer_adapter_tolerates_empty_dict(tmp_path: Path) -> None:
    """transformer 返回空对象 = 「保持原记录」（契约明文），不抛。"""
    _write_plugin(
        tmp_path,
        """
        def handle(operation, payload):
            return {}
        """,
    )
    host = _SubprocessSessionHost(tmp_path, "c2_unhandled", permissions=set(), timeout_seconds=15)
    try:
        record = ExtractedRecord(source_url="https://example.com/", record_type="t", data={})
        assert SubprocessTransformerAdapter(host).transform(record) is None
    finally:
        host.close()


# ---------------------------------------------------------------------------
# 真源表：不能是第二份手抄
# ---------------------------------------------------------------------------


def test_host_operation_map_covers_every_subprocess_adapter_type() -> None:
    """表的键必须正好是 SUBPROCESS_ADAPTER_PLUGIN_TYPES（不多不少）。"""
    from omnicrawler.plugins.plugin_contracts import SUBPROCESS_ADAPTER_PLUGIN_TYPES

    assert set(HOST_OPERATION_BY_PLUGIN_TYPE) == set(SUBPROCESS_ADAPTER_PLUGIN_TYPES), (
        "宿主操作名表的键必须与已接线扩展点集合一致；"
        "新增扩展点必须同时补表，否则市场门禁无从校验"
    )


def test_host_operation_map_is_not_empty() -> None:
    """空表会让上面那条与下面的双向锁恒真 —— 必须判红。"""
    assert HOST_OPERATION_BY_PLUGIN_TYPE
    for plugin_type, operations in HOST_OPERATION_BY_PLUGIN_TYPE.items():
        assert operations, f"{plugin_type} 的操作名列表为空"
        for operation in operations:
            assert isinstance(operation, str) and operation.strip(), operation


def test_every_mapped_operation_is_actually_sent_by_an_adapter() -> None:
    """表里的每个操作名都必须真的被某个 adapter 发出（不许有空预留）。"""
    import re

    plugins_dir = Path(__file__).resolve().parents[3] / "src" / "omnicrawler" / "plugins"
    adapter_text = (plugins_dir / "plugin_subprocess_adapter.py").read_text(encoding="utf-8")
    loader_text = (plugins_dir / "plugin_loader.py").read_text(encoding="utf-8")

    # ① 适配器直接发起的操作：self._host.call("<op>", ...)
    literal = set(re.findall(r'_host\.call\(\s*"([a-z][a-z0-9_.]*)"', adapter_text))
    # ② processor 通道的缺省操作名：operation: str = "<op>"（构造签名里的字面量）
    literal |= set(re.findall(r'operation: str = "([a-z][a-z0-9_.]*)"', adapter_text))
    # ③ parser / extractor 通道：loader 注册时以 operation="<op>" 覆盖构造参数
    literal |= set(re.findall(r'operation="([a-z][a-z0-9_.]*)"', loader_text))
    # ④ hook 事件由 f"hook.{event}" 拼出，事件表即 CONTRACT2_HOOK_EVENTS
    literal |= {f"hook.{event}" for event in CONTRACT2_HOOK_EVENTS}

    #: **按需**操作（用户点了才发，不是「声明了类型就一定会发」）。
    #: 它们不进类型驱动表，也不参与下面的双向锁 —— 插件对不认识的 action 返回
    #: {"handled": False} 是合法优雅路径（实测 lumen-drift / issue-wishlist）。
    #: 登记表在这里是为了让「为什么这两个不在表里」有据可查，而不是靠读者自己发现。
    on_demand = {"view.action", "resource.action"}

    mapped = {
        operation
        for operations in HOST_OPERATION_BY_PLUGIN_TYPE.values()
        for operation in operations
    }
    assert mapped - literal == set(), (
        f"这些操作名在表里、但没有任何 adapter 会发（空预留）: {sorted(mapped - literal)}"
    )
    assert literal - mapped - on_demand == set(), (
        f"这些操作名被 adapter 发出、但既不在表里也不是按需操作（门禁会漏检）: "
        f"{sorted(literal - mapped - on_demand)}"
    )
