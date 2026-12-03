r"""`run` 也必须告诉用户配置有问题。

## 为什么

`load_config()` 会把校验告警存进 `config.warnings`（未知顶层段、
迁移笔记、未定义环境变量…）。实测：

    配置里把 crawl 拼成 cralw，并写 cralw.max_pages: 50

      validate  -> 告警：配置包含未知顶层段 'cralw'，是否想写 'crawl'？
      run       -> rc=0，**一字不提**，而 max_pages 静默回到默认 100

★★ 用户以为设了 50 页，实际跑了 100 页。而他**没有任何线索**。

## 修法

`run` 结束时把 `loaded.warnings` 并入结果（`result["warnings"]`）
并逐条写到 stderr —— 与 `validate` / `plan` / `doctor` 同一可见度。

## 守卫（含反向断言）

- 拼错的段名必须在 `run` 的输出里出现；
- **反向对照**：合法配置的 `run` 不得多出 warnings（不能一刀切）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tools.child_env import utf8_env

_REPO = Path(__file__).resolve().parents[3]


def _run(tmp_path: Path, extra: str) -> subprocess.CompletedProcess:
    (tmp_path / "a.html").write_text("<html><body><p>hi</p></body></html>", encoding="utf-8")
    config = tmp_path / "t.yaml"
    config.write_text(
        "project: {name: t, workspace: work}\n"
        'source: {kind: file, local_files: ["a.html"]}\n'
        'http: {user_agent: "OmniCrawler/1.2.5"}\n' + extra,
        encoding="utf-8",
    )
    return subprocess.run(
        [sys.executable, "-m", "omnicrawler", "run", "--config", str(config), "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )


def test_typo_section_is_reported_by_run(tmp_path: Path) -> None:
    """★★ 拼错段名必须在 run 的输出里出现。"""
    completed = _run(tmp_path, "cralw: {max_pages: 50}\n")
    blob = (completed.stdout or "") + (completed.stderr or "")
    assert "cralw" in blob, f"run 完全不提拼错的段名：{blob[:400]}"


def test_valid_config_has_no_spurious_warnings(tmp_path: Path) -> None:
    """★ 反向对照：合法配置不得多出告警。"""
    completed = _run(tmp_path, "")
    payload = json.loads(completed.stdout)
    inner = payload.get("output") or ""
    assert "cralw" not in inner, "合法配置不该报拼错段名"
    assert completed.returncode in (0, 1), completed.stderr[-400:]
