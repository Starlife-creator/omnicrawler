r"""所有「读配置」的命令都应该告诉用户配置有问题。

## 为什么

同一份拼错段名的配置（`cralw: {max_pages: 50}`），各命令的表现：

    validate     -> 提了
    doctor       -> 提了
    preflight    -> 提了
    plan         -> 提了
    run          -> 上一轮修了
    status       -> **不提**        <- 本轮

`status` 已经把 `config_path` 报出来了，却不报这个配置自己有什么问题。
而它正是用户「不明白为什么跑成这样」时会去看的命令。

## 守卫（含反向断言）

- `status` 的输出里必须出现拼错的段名；
- **反向对照**：合法配置不得多出 warnings 字段。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tools.child_env import utf8_env

_REPO = Path(__file__).resolve().parents[3]


def _status(tmp_path: Path, extra: str) -> str:
    (tmp_path / "a.html").write_text("<html><body><p>hi</p></body></html>", encoding="utf-8")
    config = tmp_path / "t.yaml"
    config.write_text(
        "project: {name: t, workspace: work}\n"
        'source: {kind: file, local_files: ["a.html"]}\n'
        'http: {user_agent: "OmniCrawler/1.2.5"}\n' + extra,
        encoding="utf-8",
    )
    subprocess.run(
        [sys.executable, "-m", "omnicrawler", "run", "--config", str(config), "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )
    completed = subprocess.run(
        [sys.executable, "-m", "omnicrawler", "status", "--config", str(config), "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )
    return completed.stdout


def test_status_reports_typo_section(tmp_path: Path) -> None:
    """★★ 拼错段名必须在 status 的输出里出现。"""
    stdout = _status(tmp_path, "cralw: {max_pages: 50}\n")
    assert "cralw" in stdout, f"status 完全不提拼错的段名：{stdout[:400]}"


def test_valid_config_has_no_warnings_key(tmp_path: Path) -> None:
    """★ 反向对照：合法配置不得多出 warnings。"""
    stdout = _status(tmp_path, "")
    payload = json.loads(stdout)
    assert "warnings" not in payload, f"合法配置不该报 warnings：{payload.get('warnings')}"
