"""`check_subprocess_encoding` 必须扫「你会提交的那些文件」，不只是「已提交的」。

## 为什么

这个门禁原来只跑 `git ls-files`（只看**已跟踪**）。于是**刚写好、
还没 `git add` 的新文件一律被跳过**：本机绿，`git add` 之后才出现在 CI 的
扫描里，于是红在离你最远的地方。

实测记录（同一个形态，**两次**）：

1. `test_plan_output_redaction.py` —— 本机绿，CI 红；
2. `test_release_notes_format.py` —— 又一次。

判据：门禁扫的集合应该是「**你会提交的那些**」，不是「你已经提交的那些」。
否则它只能在事后告诉你，而不是在最便宜的时机。
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]


def _load_gate():
    sys.path.insert(0, str(_REPO))
    from tools.gates import check_subprocess_encoding as gate

    return gate


def test_untracked_file_is_scanned() -> None:
    """★ 核心：刚建、还没 `git add` 的 `.py` 必须出现在扫描结果里。

    用**真实文件**做判据而不是看源码里有没有 `-o`：
「同一个字符串出现在源码里」不等于那件事发生了。
    """
    gate = _load_gate()
    probe = _REPO / "tools" / "_untracked_probe_for_gate.py"
    try:
        probe.write_text("PROBE = 1\n", encoding="utf-8")
        scanned = gate.tracked_python_files(_REPO)
        assert "tools/_untracked_probe_for_gate.py" in scanned, (
            "未跟踪的新文件被忽略了 —— 这会让门禁只在 CI 上红"
        )
    finally:
        probe.unlink(missing_ok=True)


def test_tracked_file_is_still_scanned() -> None:
    """★ 反向对照：已跟踪的文件不能因为改扫描方式而丢掉。"""
    gate = _load_gate()
    scanned = set(gate.tracked_python_files(_REPO))
    assert "src/omnicrawler/cli/_main.py" in scanned
    assert "tools/gates/check_subprocess_encoding.py" in scanned


def test_ignored_directories_are_not_scanned() -> None:
    """★ 反向对照：`.venv/` 这类仍然不扫 —— 否则门禁会被第三方代码淹没。"""
    gate = _load_gate()
    scanned = gate.tracked_python_files(_REPO)
    assert scanned, "一个文件都没扫到 —— 枚举已失效"
    assert not any(path.startswith(".venv/") for path in scanned)
    assert not any(path.startswith("work/") for path in scanned)
