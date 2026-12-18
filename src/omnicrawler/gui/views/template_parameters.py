"""Template input widgets use the same declared validation as CLI rendering."""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from copy import deepcopy
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ...core.errors import ParameterValidationError
from ...templates.parameters import validate_parameters
from ..i18n import _


class TemplateParametersDialog(QDialog):
    def __init__(self, declarations: Mapping[str, Any], initial: Mapping[str, Any], parent: QWidget | None = None, *,
                 validate: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(_("模板参数"))
        self.setAccessibleName(_("模板参数与约束"))
        self.resize(560, 460)
        self.declarations = declarations
        self.validate_method = validate
        self.inputs: dict[str, QLineEdit | QComboBox] = {}
        self.edited_names: set[str] = set()
        self._native_defaults: dict[str, Any] = {}
        outer = QVBoxLayout(self)
        outer.addWidget(QLabel(_("填写当前任务参数；通过校验后仍需检查组合预览和试跑。")))
        scroll = QScrollArea(self)
        self._parameter_scroll = scroll
        scroll.setWidgetResizable(True)
        content = QWidget(scroll)
        form = QFormLayout(content)
        scroll.setWidget(content)
        outer.addWidget(scroll)
        for name, declaration in declarations.items():
            spec = declaration if isinstance(declaration, Mapping) else {"default": declaration}
            label = spec.get("label")
            display_name = _(label.strip()) if isinstance(label, str) and label.strip() else name
            default = initial.get(name, spec.get("default"))
            control: QLineEdit | QComboBox
            if "enum" in spec or spec.get("type") == "boolean":
                control = QComboBox()
                control.addItem(_("未填写"), None)
                enum_labels = spec.get("enum_labels")
                for value in spec.get("enum", [True, False]):
                    label = enum_labels.get(value) if isinstance(enum_labels, Mapping) and isinstance(value, str) else None
                    control.addItem(_(label) if isinstance(label, str) and label.strip()
                                    else json.dumps(value, ensure_ascii=False), value)
                    if type(default) is type(value) and default == value:
                        control.setCurrentIndex(control.count() - 1)
                control.currentIndexChanged.connect(lambda _index, key=name: self.edited_names.add(key))
            else:
                control = QLineEdit()
                control.setMaxLength(20000)
                if default is not None:
                    text = json.dumps(default, ensure_ascii=False) if isinstance(default, (list, dict)) else str(default)
                    control.setText(text)
                    if control.text() != text:
                        raise ValueError(_("模板参数初始值过长，无法完整显示。请使用命令行渲染模板。"))
                    # Match CLI rendering: omitted untyped defaults stay native; edits are literal text.
                    if spec.get("type") is None and isinstance(default, (int, float, list, dict)):
                        self._native_defaults[name] = deepcopy(default)
                control.textChanged.connect(lambda _text, key=name: self.edited_names.add(key))
                if spec.get("sensitive"):
                    control.setEchoMode(QLineEdit.EchoMode.Password)
                control.setPlaceholderText(str(spec.get("description", spec.get("type", ""))))
            control.setAccessibleName(display_name + (_("（必填）") if spec.get("required") else ""))
            control.setToolTip(str(spec.get("description", "")))
            self.inputs[name] = control
            caption = QLabel()
            caption.setTextFormat(Qt.TextFormat.PlainText)
            caption.setText(display_name + (" *" if spec.get("required") else ""))
            caption.setBuddy(control)
            form.addRow(caption, control)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._validate)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

    def values(self) -> dict[str, Any]:
        values = {name: control.currentData() if isinstance(control, QComboBox) else control.text()
                  for name, control in self.inputs.items()}
        for name in self._native_defaults.keys() - self.edited_names:
            values[name] = deepcopy(self._native_defaults[name])
        validated = validate_parameters(self.declarations, values, strict=True)
        return validated if self.validate_method is None else self.validate_method(validated)

    def _validate(self) -> None:
        try:
            self.values()
        except ValueError as exc:
            QMessageBox.warning(self, _("参数无效"), str(exc))
            if self.validate_method is not None and isinstance(exc, ParameterValidationError):
                target = self.inputs.get(exc.key)
                if target is not None:
                    # Run after the owned warning unwinds its nested Qt event loop.
                    # If another app dialog owns focus, leave it undisturbed.
                    def focus_error() -> None:
                        active = QApplication.activeWindow()
                        if self.isVisible() and (active is None or active is self or not active.isVisible()):
                            if active is not self:
                                self.activateWindow()
                            self._parameter_scroll.ensureWidgetVisible(target)
                            target.setFocus(Qt.FocusReason.OtherFocusReason)

                    QTimer.singleShot(0, self, focus_error)
            return
        self.accept()
