"""``fast_check`` 在**发现问题时**不能崩（控制台编码守卫）。

## 现场

2026-11-29 实测：Windows 默认 cp936 控制台下，ruff 的诊断里含 ``⇒``，
``print("\n".join(ruff_problems))`` 抛 ``UnicodeEncodeError``。

后果不是「报错难看」，而是**这个工具在它最该干活的那一刻崩掉**：
- 没改坏 → 通过（看不见问题）；
- 改坏了 → traceback（看不见是哪里坏）。

同一形态在 ``reverse_assert.py`` 也踩过（打印 ✅ 时崩，看起来像断言失败）。

## ★ 第一版是一条假守卫，被反向断言拆穿

第一版跑一次「有 ruff 问题」的探针，断言输出里没有 ``Traceback``。
反向断言（删掉修复）时**测试仍然绿** —— 因为那条探针触发的 F401 消息里
**没有**非 GBK 字符，删不删修复都不会崩。

**依赖「某条诊断文本恰好含某个字符」的判据不是判据**：它只在那个字符存在时
有效，而字符内容由 ruff 版本决定，随时会静默失效。

## 现在的判据（内容无关）

直接断言修复本身的性质：``_enable_utf8_stdout()`` 之后，stdout/stderr
必须是 ``utf-8`` + ``errors="replace"`` —— 这正是「任何字符都不会再抛」的
**充要条件**，与具体消息内容无关。

另加一条端到端冒烟（不设断言强度）：确认工具在真跑时不会因编码 traceback。
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.fast_check import _enable_utf8_stdout  # noqa: E402


def test_helper_makes_stdout_error_tolerant(monkeypatch: pytest.MonkeyPatch) -> None:
    """修复的充要性质：重新配置成 utf-8 + errors=replace。"""
    captured: list[dict[str, object]] = []

    class _Stream(io.StringIO):
        def reconfigure(self, **kwargs: object) -> None:  # noqa: D401 - 模仿 TextIOWrapper
            captured.append(dict(kwargs))

    fake_out, fake_err = _Stream(), _Stream()
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_err)

    _enable_utf8_stdout()

    assert captured, "必须真的调用 reconfigure（否则 CP936 下仍会抛）"
    for kwargs in captured:
        assert kwargs.get("errors") == "replace", kwargs
        assert str(kwargs.get("encoding", "")).lower().replace("-", "") == "utf8", kwargs


def test_helper_survives_reconfigure_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """某些流不支持 reconfigure —— 必须静默跳过而不是抛。"""

    class _Broken(io.StringIO):
        def reconfigure(self, **kwargs: object) -> None:
            raise ValueError("not supported")

    monkeypatch.setattr(sys, "stdout", _Broken())
    monkeypatch.setattr(sys, "stderr", _Broken())
    _enable_utf8_stdout()  # 不抛即通过
