"""AI 服务中心：本地模型必须**诚实标注能力边界**，且预设地址必须真的能用。

## 两条判据

1. **诚实标注**：选中「Ollama 本地模型」时，界面必须显示「本地模型适合简单字段抽取；
   复杂契约建议云端或人工复核」。选云端 / 关闭时**不**显示（否则对云端用户是噪声）。
2. **预设地址必须可用**：本地预设填的地址必须能让**无 Key 的本地提取**通过
   `extraction/ai_graph.Provider.permits_keyless_local()`。

## 第 2 条为什么重要（实测缺口）

预设原本填的是 `http://localhost:11434/v1`。而 `permits_keyless_local()` 只认
**字面回环 IP**（`ipaddress.ip_address(host).is_loopback`），`localhost` 这个
主机名被判为**非**回环 ⇒ 无 Key 的本地提取在**发起任何请求之前**就被 fail-closed 拒绝。

也就是说：用户照着 GUI 的预设配好「本地模型 + 留空 API Key」，走 AI 提取时会被
拒绝，而报错说的是「未配置 AI API key」—— 用户会去填一个**根本不需要**的 Key。
**文档写得再清楚也救不了这个**（用户看的是预填值，不是文档）。

守卫写法：这里**真的调** `permits_keyless_local()`，不比对源码里的字符串 ——
按字符串断言的话，改名 / 改默认值都拦不住，而改默认值恰恰是这次要守的东西。
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6", reason="需要 PySide6（gui extra）")

from PySide6.QtWidgets import QApplication  # noqa: E402

from omnicrawler.extraction.ai_graph import Provider  # noqa: E402
from omnicrawler.gui.views import ai_service_center as module  # noqa: E402


@pytest.fixture(scope="module")
def _app():
    return QApplication.instance() or QApplication([])


def _dialog(tmp_path):
    return module.AIServiceCenterDialog({}, workspace=tmp_path)


def _select(dialog, provider_type: str) -> None:
    index = dialog._provider_type.findData(provider_type)
    assert index >= 0, f"服务类型 {provider_type!r} 不在下拉里 —— 判据落空"
    dialog._provider_type.setCurrentIndex(index)


def test_local_selection_shows_honest_capability_hint(_app, tmp_path) -> None:
    """★ 选中本地模型时必须显示能力边界说明。"""
    dialog = _dialog(tmp_path)
    try:
        _select(dialog, "local")
        # ★ 判 `isHidden()` 而不是 `isVisible()`：控件在未 show() 的对话框里
        # `isVisible()` 恒为 False（父控件不可见），用它断言会**恒假**；
        # `_on_provider_changed` 真正改的就是 setVisible 那个状态位。
        assert dialog._local_capability_hint.isHidden() is False, (
            "选中本地模型时必须显示能力边界说明"
        )
        text = dialog._local_capability_hint.text()
        assert "简单字段抽取" in text
        assert "人工复核" in text
    finally:
        dialog.close()


@pytest.mark.parametrize("provider_type", ["disabled", "openai", "openai_compatible", "custom"])
def test_cloud_and_disabled_do_not_show_local_hint(_app, tmp_path, provider_type: str) -> None:
    """★ 非本地类型不显示本地能力说明（否则是噪声）。"""
    dialog = _dialog(tmp_path)
    try:
        _select(dialog, provider_type)
        assert dialog._local_capability_hint.isHidden() is True, (
            f"{provider_type} 不该显示本地模型的能力边界说明"
        )
    finally:
        dialog.close()


def test_local_preset_endpoint_is_usable_for_keyless_extraction(_app, tmp_path) -> None:
    """★ 预设地址必须通过 `permits_keyless_local()` —— 真实调用，不比对字符串。"""
    dialog = _dialog(tmp_path)
    try:
        _select(dialog, "local")
        base_url = dialog._base_url.text()
        model = dialog._model_name.text()
    finally:
        dialog.close()

    assert base_url, "本地预设没有填地址"
    assert model, "本地预设没有填模型名"
    provider = Provider(base_url=base_url, api_key="", model=model, allow_keyless_local=True)
    assert provider.permits_keyless_local() is True, (
        f"预设地址 {base_url!r} 无法用于无 Key 的本地提取 —— "
        "用户照预设配好会被 fail-closed 拒绝（只认字面回环 IP，不认 localhost）"
    )


def test_local_preset_does_not_require_api_key(_app, tmp_path) -> None:
    """★ 本地模型不需要 Key：API Key 输入框应被禁用且留空。"""
    dialog = _dialog(tmp_path)
    try:
        _select(dialog, "local")
        assert dialog._api_key.isEnabled() is False, "本地模型不该要求填写 API Key"
        assert dialog._api_key.text() == ""
    finally:
        dialog.close()
