"""``check_console_output_encoding`` 门禁自证（含反向用例）。

这条门禁防的是「工具在它最该干活的那一刻崩掉」：
``--help`` 崩 = 用户看不到用法；报问题崩 = 只看见 traceback、看不见哪里坏。

而 **CI 跑在 UTF-8 上永远发现不了**（那里根本不崩），只有本地中文 Windows 会撞上 ——
所以必须有本地可跑、且**证明自己会红**的门禁。
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.gates import check_console_output_encoding as gate  # noqa: E402


def test_real_repository_is_clean() -> None:
    assert gate.find_problems(_ROOT) == []
    assert gate.main([]) == 0


def test_detects_unencodable_help_text(tmp_path: Path) -> None:
    """反向用例：``↔`` 写进 help 必须被发现（这正是 2026-11-29 的现场）。"""
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    (tools_dir / "bad.py").write_text(
        "import argparse\n"
        "p = argparse.ArgumentParser(description='a ↔ b')\n"
        "p.add_argument('--x', help='Standard⇄Full')\n",
        encoding="utf-8",
    )
    problems = gate.find_problems(tmp_path)
    assert problems, "含非 cp936 字符的帮助文本必须被发现"
    chars = "".join(entry[2] for entry in problems)
    assert "↔" in chars or "⇄" in chars, chars


def test_ignores_non_help_strings(tmp_path: Path) -> None:
    """反向保护：日志/文档字符串里用 ``↔`` 是正常的，不该制造噪声红。"""
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    (tools_dir / "ok.py").write_text(
        '"""模块文档：a ↔ b。"""\n'
        "print('日志里 ↔ 没问题')\n",
        encoding="utf-8",
    )
    assert gate.find_problems(tmp_path) == []


def test_missing_tools_dir_is_failure(tmp_path: Path) -> None:
    assert gate.main(["--root", str(tmp_path)]) != 0, "扫描失效时必须判红"
