"""表单校验反馈必须真的被调用（GUI 接线守卫）。

``form_feedback.py`` 有 ``shake_widget`` / ``set_error_style`` /
``clear_error_style`` 三个函数、有 QSS 选择器 ``[validation="error"]``、
也有自己的一条单测 —— 但**没有任何视图调用过它**。用户看到的效果是：
网址格式不对时只改一行徽标文字，视线在按钮上就完全没有反馈。

## ★ 这里踩过一次「假守卫」，值得记

第一版把 ``ImportFrom`` 里的名字也算成「调用了」。反向断言当场拆穿它：
把调用行换成 ``pass`` 之后测试**仍然是绿的** —— 因为 import 那一行还在。
判据必须只数 ``Call`` 节点，import 存在与否是另一件事（而且导入未使用的名字
会被 ruff 判红，不需要这条守卫再管一遍）。

用 AST 而不是构造真窗口：``TaskCanvas`` 的构造需要完整主窗口上下文
（历史教训：真窗口会让 GUI 单测挂住）。
"""

from __future__ import annotations

import ast
from pathlib import Path

_CANVAS = Path(__file__).resolve().parents[3] / "src" / "omnicrawler" / "gui" / "views" / "task_canvas.py"


def _on_start_called_names() -> set[str]:
    """只收集 ``_on_start`` 里**真正被调用**的裸函数名（不含 import）。"""
    tree = ast.parse(_CANVAS.read_text(encoding="utf-8"), filename=str(_CANVAS))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_on_start":
            called: set[str] = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    func = sub.func
                    if isinstance(func, ast.Name):
                        called.add(func.id)
                    elif isinstance(func, ast.Attribute):
                        called.add(func.attr)
            return called
    raise AssertionError("task_canvas.py 里找不到 _on_start")


def test_invalid_url_path_uses_form_feedback() -> None:
    called = _on_start_called_names()
    assert "set_error_style" in called, "校验失败必须调用 set_error_style（否则红框 QSS 永不生效）"
    assert "shake_widget" in called, "校验失败必须调用 shake_widget（颜色之外的第二通道）"


def test_valid_path_clears_error_style() -> None:
    called = _on_start_called_names()
    assert "clear_error_style" in called, "输入合法后必须清掉错误态，否则红框会永久粘住"
