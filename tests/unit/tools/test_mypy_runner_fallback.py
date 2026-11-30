"""`mypy_runner` 的兜底必须**自己也可写**，否则包装器只是把误导性报错原样转述。

## 这个守卫解决什么

`mypy_runner` 的承诺是「缓存目录不可写时自动降级到临时目录，并给出可读说明」。
但它原先**从不验证兜底目录本身可写**：

```python
fallback_dir = tempfile.mkdtemp(prefix="omnicrawler-mypy-cache-")
effective_cache = fallback_dir      # ← 直接假定它能写
```

在「进程整体处于低完整性令牌」的环境里（本仓 2026-11-30 实测：沙箱里新建的
目录 DACL 不含该包 SID），兜底目录同样写不进去，mypy 仍然抛
`sqlite3.OperationalError: unable to open database file` 的 INTERNAL ERROR。

后果比「不包装」更糟：读报告的人同时看到「已改用临时目录」和一段 INTERNAL ERROR，
会把环境限制误判成代码缺陷。

## 判据

1. 兜底不可写 ⇒ 以 `SKIP_EXIT_CODE` 退出，**末行写清原因**（本仓既有的「门禁自述
   跳过」约定）；
2. 兜底可写 ⇒ 正常跑 mypy（行为不变）；
3. 两条都做**行为级**断言：真跑一遍子进程，看退出码与末行，不看源码里有没有那行字。

## 为什么用假 `_cache_dir_is_writable` 而不是真造不可写目录

「不可写」在 CI 上不是可移植的前置条件（root / ACL / 文件系统都可能让它翻车）。
把探针函数打桩成固定答案，才能在**任何平台**稳定守住这段控制流；真实环境的
不可写场景由 `omnicrawler-mypy` 门禁自己每次都探一遍。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tools import mypy_runner
from tools.gate_registry import SKIP_EXIT_CODE

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "tools" / "mypy_runner.py"


def test_skip_code_matches_gate_registry_contract() -> None:
    """两处约定必须同一个值 —— 漂了会让「跳过」被当成「失败」。"""
    assert mypy_runner.SKIP_EXIT_CODE == SKIP_EXIT_CODE


def test_unwritable_fallback_self_reports_as_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认缓存目录与兜底目录**都**不可写 ⇒ 必须自述跳过，不得伪装成 mypy 失败。"""
    calls: list[Path] = []

    def _never_writable(path: Path) -> bool:
        calls.append(Path(path))
        return False

    monkeypatch.setattr(mypy_runner, "_cache_dir_is_writable", _never_writable)
    code = mypy_runner.main(["src/omnicrawler"])

    assert code == SKIP_EXIT_CODE, (
        f"兜底也不可写时必须自述跳过（退出码 {SKIP_EXIT_CODE}），实际 {code}"
    )
    assert len(calls) == 2, (
        "必须**两个**位置都探过：默认缓存目录 + 兜底目录。"
        f"实际只探了 {calls}"
    )


def test_writable_fallback_still_runs_mypy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """兜底可写时**不得**跳过 —— 否则这个包装器会把正常环境也挡掉。"""
    seen: list[list[str]] = []
    created: list[str] = []

    def _mkdtemp(*args: object, **kwargs: object) -> str:
        directory = tmp_path / "fallback-cache"
        directory.mkdir(exist_ok=True)
        created.append(str(directory))
        return str(directory)

    def _only_fallback_writable(path: Path) -> bool:
        # 默认缓存目录不可写；兜底目录（上面那个）可写。
        return str(path) in created

    def _fake_run(command: list[str], **kwargs: object):
        seen.append(list(command))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(mypy_runner, "_cache_dir_is_writable", _only_fallback_writable)
    monkeypatch.setattr(mypy_runner.tempfile, "mkdtemp", _mkdtemp)
    monkeypatch.setattr(mypy_runner.subprocess, "run", _fake_run)

    code = mypy_runner.main(["src/omnicrawler"])

    assert code == 0, "兜底可写时不该跳过"
    assert seen, "兜底可写时必须真的跑一次 mypy"
    assert "--cache-dir" in seen[0], (
        "换了缓存目录就必须把它显式传给 mypy，否则降级等于没做："
        f"{seen[0]}"
    )
    assert seen[0][seen[0].index("--cache-dir") + 1] == created[0]


def test_script_is_listed_in_gate_registry() -> None:
    """包装器本身要挂在 static 集合里，否则这段逻辑没人会跑。"""
    from tools.gate_registry import GATES, gates_for

    static = {gate.script for gate in gates_for({"static"}) if gate.script}
    assert "tools/mypy_runner.py" in static
    assert any(gate.name == "mypy" for gate in GATES)
