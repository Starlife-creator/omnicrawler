"""重新生成 `.pot` 之后，`.po` 覆盖率必须仍然过门禁（本地能抓到，别等 CI）。

## 这次真实踩的坑（2026-11-29）

我重新生成 `locale/omnicrawler-gui.pot`（删死代码时顺带跑的），条目从 2239 涨到 2348，
而 `locale/en_US/LC_MESSAGES/omnicrawler-gui.po` 里的译文数没变 ⇒ 覆盖率
**20.19% → 19.25%**，正好掉到 CI 的 20% 阈值下。

后果链：

1. 本地 `self_verify --set static` **不包含** i18n 门禁 ⇒ 40 个提交全绿；
2. 推送后 CI 三平台（ubuntu / windows / macos）**同一条** i18n 步骤全红；
3. 而这条门禁本来就在 `quality.yml` 里 —— 问题不是判据缺失，是**本地不跑它**。

## 两道修法

1. `tools/gate_registry.py` 增补 `check_i18n_coverage` 到 `static` 集合
   （与 CI 同一命令、同一阈值）—— 这是根因修复；
2. 本文件是**行为判据**：真跑一次 `i18n_stats --check`，断言它退出 0。
   即使将来有人把门禁从 registry 里挪走，这条仍然会红。

## 为什么还要单独一条

门禁登记只证明「登记了」；不证明「真的过」。本文件真跑，所以两者互补。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _registered_i18n_gate():
    from tools.gate_registry import GATES

    for gate in GATES:
        if gate.name == "check_i18n_coverage":
            return gate
    return None


def test_i18n_coverage_meets_the_gate() -> None:
    """★ 真跑一次覆盖率门禁 —— **命令取自 registry**，不在这里抄一份。

    第一版把 ``--min-coverage 0.20`` 写死在测试里：那样「registry 里的阈值被改高」
    测试仍然会绿（它跑的是自己抄的那份），反向断言当场拆穿。
    现在命令来自 ``gate.args``，registry 就是唯一真源。
    """
    gate = _registered_i18n_gate()
    assert gate is not None, "registry 里找不到 check_i18n_coverage"
    completed = subprocess.run(
        [sys.executable, *gate.args],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"},
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    assert completed.returncode == 0, (
        "i18n 覆盖率低于门禁阈值 —— 重新生成 .pot 后必须同步补译 .po。\n"
        f"命令: {gate.args}\n{output[-800:]}"
    )


def test_i18n_coverage_gate_is_registered_in_static() -> None:
    """门禁必须在 `static` 集合里，否则本地改 .pot 不会红（这次的根因）。"""
    from tools.gate_registry import GATES

    names = {gate.name for gate in GATES if "static" in gate.sets}
    assert "check_i18n_coverage" in names, (
        "check_i18n_coverage 不在 static 集合 —— 本地又会在「i18n 掉下去」时保持绿"
    )
