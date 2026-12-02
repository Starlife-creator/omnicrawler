"""退出码契约：**2 = 用法或校验失败**。配置不合法就不能返 1。

## 为什么

这个契约写在**三处**，内容完全一致：

- `docs/AGENT_GUIDE.md` §退出码
- `cli/_main.EXIT_CODE_HELP`（`--help` 末尾）
- `tools/gates/check_agent_surface.py` 的 `EXIT_CODE_CONVENTION`

而**实测配置校验失败一律返 1**：

    omnicrawler validate -c <校验不通过的配置>  ->  1

于是三码契约的**唯一理由**（区分「改输入」与「重试」）
在最常见的一类失败上完全不成立：脚本把「配置写错了」当成「网络抖了」。

## 修法

把退出码定义在**异常类**上，而不是在 CLI 里按类名猜：

- `OmniCrawlError.exit_code = 1`（默认，运行期失败）；
- `ConfigParseError.exit_code = 2`（配置不合法 ⇒ 改输入）。

两个退出点（`_main` 的错误边界、`_json_envelope.run_with_envelope`）
都从 `getattr(exc, "exit_code", 1)` 取值。**默认仍是 1**：
只有自己声明了这个码的异常才改变行为，不会把未分类的失败也当成用法错误。

## 守卫（含反向断言）

- 配置校验失败必须返 **2**（`--json` 与不带 `--json` 两进程都验）；
- **envelope 里的 `exit_code` 必须等于进程实际退出码**；
- **反向对照**：未分类的运行期失败仍必须是 **1**（不能一律变 2）；
- **反向对照**：缺必填参数仍必须是 **2**（argparse 自己的路径，不能被这次改动打乱）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tools.child_env import utf8_env

_REPO = Path(__file__).resolve().parents[3]

_INVALID_CONFIG = (
    "project: {name: t, workspace: work}\n"
    "source: {kind: static_html}\n"
    'http: {user_agent: "t@example.com"}\n'
)


def _run(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "omnicrawler", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )


def test_invalid_config_exits_2(tmp_path: Path) -> None:
    """★ 核心：配置校验失败 = 用法/校验失败 = 2。"""
    config = tmp_path / "bad.yaml"
    config.write_text(_INVALID_CONFIG, encoding="utf-8")
    completed = _run(tmp_path, "validate", "--config", str(config))
    assert completed.returncode == 2, (
        f"配置不合法却退 {completed.returncode} —— 脚本会把它当成「可重试的运行期失败」"
    )


def test_invalid_config_json_exit_code_matches_process(tmp_path: Path) -> None:
    """★ envelope 里的 `exit_code` 必须等于进程实际退出码。

    这两个数不一致时，agent 会取信一个、脚本会取信另一个。
    """
    config = tmp_path / "bad.yaml"
    config.write_text(_INVALID_CONFIG, encoding="utf-8")
    completed = _run(tmp_path, "validate", "--config", str(config), "--json")
    payload = json.loads(completed.stdout.strip())
    assert payload["exit_code"] == completed.returncode, (
        f"envelope 说 {payload['exit_code']}，进程实际 {completed.returncode}"
    )
    assert completed.returncode == 2


def test_missing_config_file_exits_1(tmp_path: Path) -> None:
    """★ 反向对照：未分类的运行期失败仍必须是 1。

    `FileNotFoundError` 没声明 `exit_code` ⇒ 默认 1。不能因为这次改动
    把**所有**失败都当成用法错误。
    """
    completed = _run(tmp_path, "validate", "--config", str(tmp_path / "nope.yaml"))
    assert completed.returncode == 1, f"未分类失败被误判为 {completed.returncode}"


def test_missing_required_argument_still_exits_2(tmp_path: Path) -> None:
    """★ 反向对照：argparse 自己的参数错误仍是 2。"""
    completed = _run(tmp_path, "validate", "--json")
    assert completed.returncode == 2, completed.stderr[-300:]
