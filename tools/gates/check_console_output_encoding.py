"""门禁：控制台输出路径上的文案必须能被 cp936 编码（否则 --help 会崩）。

## 这个门禁解决什么

2026-11-29 实测两处：

| 位置 | 症状 |
|---|---|
| ``tools/portable/portable_archive_smoke.py`` 的 ``--help`` | 帮助文本含 ``↔``（U+2194），cp936 下 ``argparse.print_help()`` 抛 ``UnicodeEncodeError`` |
| ``tools/fast_check.py`` 报 ruff 问题时 | 诊断含 ``⇒``，``print()`` 抛 ``UnicodeEncodeError`` |

两处的共同点是**工具在它最该干活的那一刻崩掉**：``--help`` 崩 = 用户看不到用法；
报问题崩 = 只看见 traceback、看不见哪里坏。而 CI 跑在 UTF-8 上**永远发现不了**
（那里根本不崩），所以只有本地中文 Windows 会撞上。

## 判据

对 **argparse 的 help / description 字符串**（用户一定会打印到控制台的那些），
要求其字符都能被 ``cp936`` 编码。

为什么只查 argparse 的 help：那才是「必然走控制台」的文案。日志、错误消息、
文档字符串里用 ``↔`` / ``→`` 是正常的（它们在 GUI / UTF-8 文件里，且
``core/logging_utils`` 的 handler 已按 UTF-8 打开文件）。把全部源码都判会
制造大量噪声红，而**噪声红的门禁等于没有门禁**。

## 为什么允许 ``→`` 却不允许 ``↔``？——不，一视同仁

两者都不在 cp936 里。判据就是「能不能被 cp936 编码」，不维护字符白名单：
白名单会漏，而 ``str.encode("cp936")`` 是事实。
"""
from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

OK_MARK = "[OK]"
BAD_MARK = "[FAIL]"

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

#: 扫描范围：这两个目录里有**独立 CLI 入口**的脚本（用户会跑 --help）。
_SCAN_DIRS = ("tools",)

#: 这些调用产出的字符串会进 argparse 的 help/description。
_HELP_KWARGS = frozenset({"help", "description", "epilog", "usage", "metavar"})


def _is_console_safe(text: str) -> bool:
    try:
        text.encode("cp936")
    except UnicodeEncodeError:
        return False
    return True


def _bad_chars(text: str) -> list[str]:
    bad: list[str] = []
    for char in text:
        try:
            char.encode("cp936")
        except UnicodeEncodeError:
            if char not in bad:
                bad.append(char)
    return bad


def find_problems(root: Path) -> list[tuple[str, int, str, str]]:
    """返回 [(相对路径, 行号, 不可编码字符, 文案片段)]。"""
    problems: list[tuple[str, int, str, str]] = []
    for directory in _SCAN_DIRS:
        for path in sorted((root / directory).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                for keyword in node.keywords:
                    if keyword.arg not in _HELP_KWARGS:
                        continue
                    value = keyword.value
                    if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
                        continue
                    if _is_console_safe(value.value):
                        continue
                    problems.append(
                        (
                            str(path.relative_to(root)),
                            value.lineno,
                            "".join(_bad_chars(value.value)),
                            value.value.strip().replace("\n", " ")[:60],
                        )
                    )
    return problems


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass

    parser = argparse.ArgumentParser(description="控制台文案编码门禁")
    parser.add_argument("--root", default=str(_ROOT))
    args = parser.parse_args(argv)

    root = Path(args.root)
    if not (root / "tools").is_dir():
        print(f"{BAD_MARK} 找不到 {root}/tools —— 扫描失效，判红")
        return 1

    problems = find_problems(root)
    if problems:
        print(f"{BAD_MARK} 以下 argparse 文案含 cp936 无法编码的字符（--help 会崩）：")
        for rel, line, chars, snippet in problems:
            print(f"  {rel}:{line}  不可编码字符={chars!r}")
            print(f"      {snippet}")
        print()
        # ★ 2026-12-04：这一行**本身**曾被判红 —— 它在"报问题"时打印不可编码字符，
        #   于是一个报错路径自己会先崩（UnicodeEncodeError），用户只看见 traceback。
        #   判据：报错文案不得使用它正在检查的那类字符。
        print("修法：帮助文本是控制台输出，改用 ASCII 能表示的符号（例如 '<->' 代替双向箭头）。")
        return 1

    print(f"{OK_MARK} 所有 argparse 帮助文案都能被 cp936 编码")
    return 0


if __name__ == "__main__":
    sys.exit(main())
