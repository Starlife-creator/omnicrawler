"""`tools/console_io`：本机代码页写不出的字符要**降级**，不能让工具在报错那一刻崩掉。

## 现场（三次，同一类）

| 位置 | 症状 |
|---|---|
| `portable_archive_smoke.py --help` | 帮助含 `↔`，cp936 下 argparse 抛 UnicodeEncodeError |
| `fast_check.py` 报 ruff 问题 | 诊断含 `⇒`，print 抛 UnicodeEncodeError |
| `check_test_cleanliness.py` 报污染 | 提示含 `⇒`，**在它抓到问题的同一刻**崩掉 |

第三处是 2026-12-04 实测：门禁抓到了东西，却在打印说明时抛异常 ——
用户看到的是 traceback，而不是「哪些文件被污染了」。这比门禁不报更糟。

## 判据

**不是**把文案改成 ASCII，而是按输出流的真实编码降级：
能编码就原样返回（UTF-8 终端一字不改），不能就先换常见符号再兜 `?`。
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.console_io import console_safe, safe_print, safe_write  # noqa: E402


def test_utf8_output_is_untouched() -> None:
    """★ 不能为了兼容 cp936 而改掉 UTF-8 终端的输出（信息一点不能少）。"""
    text = "保存失败 ⇒ 请检查路径 ✓"
    assert console_safe(text, encoding="utf-8") == text


def test_cp936_substitutes_common_symbols() -> None:
    """★ 有 ASCII 替身的符号要**保住语义**，不能一律变成问号。"""
    assert console_safe("a ⇒ b", encoding="cp936") == "a => b"
    assert console_safe("x ↔ y", encoding="cp936") == "x <-> y"
    assert console_safe("✓ done", encoding="cp936") == "[OK] done"
    assert console_safe("✗ bad", encoding="cp936") == "[FAIL] bad"


def test_cp936_result_is_actually_encodable() -> None:
    """判据的核心：返回值的**每一个字符**都必须能编码（否则写出去仍然崩）。"""
    nasty = "失败 ⇒ 见 ↔ 文档 ✓ ✗ ⚠ ★ 中文"
    for encoding in ("cp936", "latin-1", "ascii"):
        out = console_safe(nasty, encoding=encoding)
        out.encode(encoding)  # 不抛 ⇒ 通过


def test_safe_print_does_not_raise_on_cp936_stream() -> None:
    """★ 现场复现：`print` 会抛的那一行文案，`safe_print` 必须写成功。"""
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp936", errors="strict")
    safe_print("目录 ⇒ 源码树，✓ 已清理", file=stream)
    stream.flush()
    text = raw.getvalue().decode("cp936")
    assert "=>" in text and "[OK]" in text


def test_safe_print_keeps_utf8_bytes() -> None:
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="utf-8", errors="strict")
    safe_print("目录 ⇒ 源码树", file=stream)
    stream.flush()
    assert "⇒" in raw.getvalue().decode("utf-8")


def test_safe_write_flushes() -> None:
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="utf-8")
    safe_write("abc", stream=stream)
    assert raw.getvalue() == b"abc"


def test_unknown_encoding_falls_back_to_ascii() -> None:
    """★ 编码名本身不认识时也不能崩（极少见，但崩溃点会很难查）。"""
    out = console_safe("失败 ⇒ ✓", encoding="no-such-codec")
    out.encode("ascii")  # 不抛 ⇒ 通过
