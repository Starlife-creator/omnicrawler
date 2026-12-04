"""控制台输出：把「本机代码页写不出的字符」降级，而不是让工具在报错那一刻崩掉。

## 为什么需要它（实测两次，同一类故障）

2026-11-29 实测两处，2026-12-04 又实测一处：

| 位置 | 症状 |
|---|---|
| `tools/portable/portable_archive_smoke.py` 的 `--help` | 帮助文本含 `↔`，cp936 下 `argparse.print_help()` 抛 `UnicodeEncodeError` |
| `tools/fast_check.py` 报 ruff 问题 | 诊断含 `⇒`，`print()` 抛 `UnicodeEncodeError` |
| `tools/qa/check_test_cleanliness.py` 报污染 | 提示文本含 `⇒`，**在它抓到问题的同一刻**崩掉 |

第三处是本轮实测：门禁抓到了东西，却在打印说明时抛异常 —— 用户看到的是
traceback，而不是「哪些文件被污染了」。这比门禁不报更糟：它让人以为工具坏了。

## 判据

**不是**把文案改成 ASCII（那会让中文说明变得干瘪），而是**按输出流的真实编码
做降级**：能编码就原样写；不能就先把常用符号换成 ASCII 替身，再把剩下的不可编码
字符替换成 `?`。这样：

* UTF-8 终端（CI、Linux）上一字不改，信息一点不少；
* cp936 / GBK 终端上**不崩**，且语义仍然可读（`⇒` → `=>`，`✓` → `[OK]`）。

## 与 `check_console_output_encoding` 的分工

那条门禁守的是 **argparse 的 help/description**（用户一定会打印的文案），
要求它们本身就 cp936 安全 —— 因为 `print_help()` 不走本模块。

本模块守的是**运行期输出**：报错、结果摘要、进度提示。这些文案里出现
`⇒` / `✓` 是合理的（它们够短、够清楚），只要**写出去的那一刻不崩**即可。
两者不是替代关系：**新加 argparse 文案仍然要用 ASCII 符号**。

## 用法

    from tools.console_io import safe_print

    safe_print(f"[FAIL] 这些目录 ⇒ 源码树")   # cp936 下自动写成 "=>"

    # 也要保证 print 本身不抛（进程退出码、CI 采集同理）
    raise SystemExit(main())
"""

from __future__ import annotations

import sys
from typing import Any, TextIO

__all__ = ["console_safe", "safe_print", "safe_write"]

#: 常用符号的 ASCII 替身。**顺序无关**（逐字符替换）。
#:
#: 只放"出现在本仓工具输出里"的那几个：加多了会让文案在 CP936 上变得难认，
#: 加少了就退化成一堆 `?`。判断标准是「这个字符在本机代码页里真的没有」。
_SUBSTITUTES: dict[str, str] = {
    "⇒": "=>",
    "↔": "<->",
    "⇄": "<->",
    "→": "->",
    "←": "<-",
    "✓": "[OK]",
    "✔": "[OK]",
    "✗": "[FAIL]",
    "✘": "[FAIL]",
    "⚠": "!",
    "★": "*",
    "·": "-",
    "≈": "~",
    "≤": "<=",
    "≥": ">=",
}


def _encoding_of(stream: TextIO | None) -> str:
    """取输出流的编码；拿不到就按 utf-8（最宽松，绝不误降级）。"""
    name = getattr(stream, "encoding", None) or "utf-8"
    return name


def console_safe(text: str, *, stream: TextIO | None = None, encoding: str | None = None) -> str:
    """把 *text* 换成**该输出流能编码**的等价文本。

    Args:
        text: 待写出的文本。
        stream: 目标输出流；缺省 `sys.stdout`。
        encoding: 显式指定编码（测试用）；优先于 *stream*。

    Returns:
        可以直接 `write` 的字符串。**编码能表示时原样返回**（不引入任何改动）。
    """
    codepage = encoding or _encoding_of(stream or sys.stdout)
    try:
        text.encode(codepage)
        return text
    except (UnicodeEncodeError, LookupError):
        pass
    # 先做符号替换（保住语义），再把剩余不可编码字符降级成 "?"。
    replaced = "".join(_SUBSTITUTES.get(char, char) for char in text)
    try:
        replaced.encode(codepage)
        return replaced
    except (UnicodeEncodeError, LookupError):
        try:
            return replaced.encode(codepage, errors="replace").decode(codepage, errors="replace")
        except (UnicodeEncodeError, LookupError):
            # 编码名本身不认识（极少见）：退回纯 ASCII 可打印集合。
            return replaced.encode("ascii", errors="replace").decode("ascii")


def safe_write(text: str, *, stream: TextIO | None = None, end: str = "", encoding: str | None = None) -> None:
    """把 *text* 安全写到 *stream*（缺省 stdout）。"""
    target = stream or sys.stdout
    target.write(console_safe(text + end, stream=target, encoding=encoding))
    target.flush()


def safe_print(*args: Any, sep: str = " ", end: str = "\n", file: TextIO | None = None, **_: Any) -> None:
    """`print` 的替身：写之前先按目标流的编码降级，**永不抛 UnicodeEncodeError**。"""
    safe_write(sep.join(str(arg) for arg in args), stream=file, end=end)
