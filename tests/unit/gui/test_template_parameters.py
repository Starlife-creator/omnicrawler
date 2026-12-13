"""`gui/views/template_parameters.py` 的守卫：模板参数对话框的**校验契约**。

## 为什么这个模块值得测（此前 0% 覆盖）

它把「用户填的字符串」交给 `validate_parameters(..., strict=True)` 之后才
放行。两个关键契约：

1. **校验不过就不许关**（`_validate` 走 `QMessageBox.warning` 并 `return`，
   不调 `accept()`）—— 否则非法参数会被静默接受，错误在**跑任务时**才爆；
2. **`values()` 必须返回校验后的规范化值**，而不是控件里的原始字符串
   （`QComboBox` 存的是 `currentData()`，可能是 bool/int 而不是文本）。

## 边界

不验外观布局。`QMessageBox.warning` 是模态的，这里 monkeypatch 掉它，
只断言「是否被调用」与「对话框有没有 accept」—— 那才是行为差异。
"""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="需要 PySide6（gui extra）")

from PySide6.QtWidgets import QFormLayout, QLabel, QLineEdit, QMessageBox  # noqa: E402

from omnicrawler.gui.views import template_parameters as tp  # noqa: E402


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """拦截模态警告框，记录消息。"""
    seen: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning",
        staticmethod(lambda _parent, _title, text: seen.append(str(text))),
    )
    return seen


def _make(declarations, initial=None, *, qapp):
    return tp.TemplateParametersDialog(declarations, initial or {})


def test_values_normalizes_combo_to_underlying_data(qapp) -> None:
    """`QComboBox` 必须返回 `currentData()`（bool），不是显示文本。"""
    dialog = _make({"flag": {"type": "boolean", "enum": [True, False]}}, {"flag": False}, qapp=qapp)
    try:
        values = dialog.values()
        assert values.get("flag") is False, f"combo 取了显示文本而非数据：{values}"
    finally:
        dialog.deleteLater()


def test_values_reads_line_edit_text(qapp) -> None:
    """文本框的参数必须原样读出。"""
    dialog = _make({"name": {"type": "string", "default": "abc"}}, qapp=qapp)
    try:
        assert dialog.values().get("name") == "abc"
    finally:
        dialog.deleteLater()


def test_invalid_parameter_does_not_accept_the_dialog(qapp, warnings) -> None:
    """**核心守卫**：校验失败时不得 accept，且必须提示用户。

    如果这里 accept 了，非法参数会被静默接受 —— 任务跑到一半才失败。
    """
    dialog = _make({"count": {"type": "integer", "required": True}}, qapp=qapp)
    try:
        # 把必填项清空
        control = dialog.inputs["count"]
        assert isinstance(control, QLineEdit)
        control.setText("")
        dialog._validate()
        assert warnings, "校验失败却没有提示用户"
        assert dialog.result() != dialog.DialogCode.Accepted, (
            "校验失败仍然 accept 了 —— 非法参数会被静默接受"
        )
    finally:
        dialog.deleteLater()


def test_valid_parameter_accepts(qapp, warnings) -> None:
    """合法参数必须 accept，且不弹警告。"""
    dialog = _make({"count": {"type": "integer", "required": True, "default": 3}}, qapp=qapp)
    try:
        dialog._validate()
        assert not warnings, f"合法参数却报了警告：{warnings}"
        assert dialog.result() == dialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()


def test_sensitive_parameter_uses_password_echo(qapp) -> None:
    """标了 `sensitive` 的参数必须遮蔽输入（不能明文显示密钥）。"""
    dialog = _make({"token": {"type": "string", "sensitive": True}}, qapp=qapp)
    try:
        control = dialog.inputs["token"]
        assert isinstance(control, QLineEdit)
        assert control.echoMode() == QLineEdit.EchoMode.Password, (
            "sensitive 参数没有遮蔽输入 —— 密钥会明文显示在界面上"
        )
    finally:
        dialog.deleteLater()


def test_required_parameter_is_marked_accessible(qapp) -> None:
    """必填项的无障碍名称必须带「（必填）」标记（屏幕阅读器靠它）。"""
    dialog = _make({"must": {"type": "string", "required": True}}, qapp=qapp)
    try:
        assert "必填" in dialog.inputs["must"].accessibleName()
    finally:
        dialog.deleteLater()


@pytest.mark.parametrize("default", [100, 0, False, 1.5, ["007", 2, False], {"limit": 10}])
def test_untyped_defaults_keep_their_native_type_until_edited(qapp, default):
    from omnicrawler.templates.parameters import validate_parameters

    spec = {"value": {"default": default}, "limit": {"type": "integer", "default": 1}}
    dialog = _make(spec, qapp=qapp)
    try:
        dialog.inputs["limit"].setText("007")
        actual = dialog.values()
        assert actual == validate_parameters(spec, {"limit": "007"}, strict=True)
        assert type(actual["value"]) is type(default)
        assert type(actual["limit"]) is int and actual["limit"] == 7
        for text in ("007", "false", "007/local", '["test"]'):
            dialog.inputs["value"].setText(text)
            assert dialog.values()["value"] == text
    finally:
        dialog.deleteLater()


def test_nontext_initial_is_visible_and_isolated(qapp):
    initial = {"options": {"limit": 4}}
    dialog = _make({"options": {"default": "unused"}}, initial, qapp=qapp)
    try:
        values = dialog.values()
        assert values == initial
        values["options"]["limit"] = 9
        assert dialog.values()["options"] == {"limit": 4}
        assert initial["options"]["limit"] == 4
    finally:
        dialog.deleteLater()


def test_oversized_default_is_never_shown_as_an_accepted_prefix(qapp):
    with pytest.raises(ValueError) as error:
        _make({"options": {"default": ["private-example" * 2000]}}, qapp=qapp)
    assert "private-example" not in str(error.value)


def test_default_types_match_cli_render_after_gui_draft_and_editor_round_trip(qapp, tmp_path, monkeypatch):
    import json

    import yaml

    from omnicrawler.cli import main
    from omnicrawler.gui.core.config_serializer import load_yaml, save_yaml
    from omnicrawler.services.market_template_trial import write_new_draft
    from omnicrawler.templates.template_catalog import TemplateCatalog

    monkeypatch.chdir(tmp_path)
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "local.yaml").write_text(
        "template:\n  id: local/search\n  name: Search\n  placeholders:\n"
        "    query: {required: true}\n    page_size: {default: 100}\n"
        "    flags: {default: [true, false]}\n    full: {default: false}\n"
        "project: {name: search}\nsource:\n  kind: rest\n  seeds: ['https://catalog.invalid/search']\n"
        "  params: {q: '{{query}}', size: '{{page_size}}', flags: '{{flags}}', full: '{{full}}'}\n",
        encoding="utf-8",
    )
    catalog = TemplateCatalog(templates)
    record, = catalog.discover()
    dialog = _make(record.metadata.placeholders, qapp=qapp)
    try:
        dialog.inputs["query"].setText("007/books")
        draft = catalog.render(record, dialog.values())
        write_new_draft(tmp_path / "draft.yaml", draft)
    finally:
        dialog.deleteLater()
    save_yaml(load_yaml(tmp_path / "draft.yaml"), tmp_path / "saved.yaml")
    main(["templates", "render", "local/search", "--set", "query=007/books", "-o", str(tmp_path / "cli.yaml")])
    expected = catalog.render(record, {"query": "007/books"})["source"]["params"]
    assert expected == {"q": "007/books", "size": 100, "flags": [True, False], "full": False}
    for name in ("cli.yaml", "draft.yaml", "saved.yaml"):
        data = yaml.safe_load((tmp_path / name).read_text(encoding="utf-8"))
        assert json.dumps(data["source"]["params"], sort_keys=True) == json.dumps(expected, sort_keys=True)


def test_labels_are_display_only_and_fall_back_to_parameter_keys(qapp) -> None:
    dialog = _make({
        "limit": {"label": "最大条数", "type": "integer", "required": True, "default": 5, "minimum": 1},
        "limit_copy": {"label": "最大条数", "type": "integer", "default": 9},
        "legacy": {"label": "  ", "default": "value"},
        "flag": {"type": "boolean", "default": False},
    }, {"limit": 3}, qapp=qapp)
    try:
        form = dialog.findChild(QFormLayout)
        assert form is not None
        for key, caption, accessible in (
            ("limit", "最大条数 *", "最大条数" + tp._("（必填）")),
            ("limit_copy", "最大条数", "最大条数"),
            ("legacy", "legacy", "legacy"),
            ("flag", "flag", "flag"),
        ):
            control = dialog.inputs[key]
            label = form.labelForField(control)
            assert isinstance(label, QLabel) and label.text() == caption and label.buddy() is control
            assert control.accessibleName() == accessible
        assert dialog.values() == {"limit": 3, "limit_copy": 9, "legacy": "value", "flag": False}
        dialog.inputs["limit"].setText("0")
        with pytest.raises(ValueError, match="limit"):
            dialog.values()
    finally:
        dialog.deleteLater()
