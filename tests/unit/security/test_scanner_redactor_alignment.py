r"""扫描器必须与脱敏器对齐：脱敏器认为敏感的，扫描器也得认。

## 为什么

`security/security_audit.py` 的 `scan_config_text()` 是**发布前的明文凭据闸门**：
`plan --output`、`preflight`、工作区导出、市场导入都要先过它。

实测（2026-12-03）：

    scan_config_text('source: {seeds: ["https://h/x?token=pw"]}')  ->  ok=True！

而脱敏器 `security.redaction.redact_log_text()` 明确把 `?token=` 当敏感（会换成
`<redacted>`）。**两边说的不是同一件事**。

后果：这类配置能带着明文密钥通过发布前扫描。

## 修法

把脱敏器的取舍镜像成一条扫描规则（同一个关键词集合）。

★ 这不是「多报一条」的问题：上一轮已经发现过一次「扫描器不认\u81ea\u5df1\u7684占\u4f4d\u7b26\u300d，
那次是**多报**（导致写不出去）；这次是**漏报**（导致密钥流出）。
两个方向都要守。

## 守卫（含反向断言）

- `seeds: ["https://h/x?token=pw"]` 必须被报；
- **反向对照**：普通参数（`?page=2`）不得被报；
- **反向対照**：已脱敏的 `?token=<redacted>` 不得被报；
- **反向対照**：上一轮修的「占位符不得被当成密码」仍绿；
- **端到端**：带 `?api_key=` 的配置仍能 `plan --output` 写出去（脱敏后不该被拦）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from omnicrawler.security.security_audit import scan_config_text
from tools.child_env import utf8_env

_REPO = Path(__file__).resolve().parents[3]


def test_query_parameter_credentials_are_reported() -> None:
    """★ 核心：`?token=pw` 必须被报。此前 `ok=True`。"""
    report = scan_config_text('source: {seeds: ["https://h/x?token=pw"]}')
    assert report["ok"] is False, f"查询参数里的凭据没被报：{report}"
    assert report["findings"], report


def test_api_key_query_parameter_is_reported() -> None:
    """★ `?api_key=` 同样必须被报。"""
    report = scan_config_text('source: {seeds: ["https://h/x?api_key=sk-live-1"]}')
    assert report["ok"] is False, report


def test_harmless_query_parameters_are_not_reported() -> None:
    """★ 反向对照：`?page=2` 不得被报（否则正常配置导不出去）。"""
    report = scan_config_text('source: {seeds: ["https://h/x?page=2&sort=asc"]}')
    assert report["ok"] is True, report


def test_already_redacted_query_is_not_reported() -> None:
    """★ 反向対照：脱敏后的 `?token=<redacted>` 不得被报 —— 否则一定写不出去。"""
    report = scan_config_text('source: {seeds: ["https://h/x?token=<redacted>"]}')
    assert report["ok"] is True, report


def test_userinfo_placeholder_still_accepted() -> None:
    """★ 反向対照：上一轮修的「占位符不得被当成密码」仍绿。"""
    report = scan_config_text('source: {seeds: ["https://alice:<redacted>@h:1/x"]}')
    assert report["ok"] is True, report


def test_plan_output_still_writable_with_query_credential(tmp_path: Path) -> None:
    """★ 端到端：脱敏后的计划仍能写出去。

    这条防的是反方向的回归：新增扫描规则若把占位符也当成密钥，
`plan --output` 会变成永远写不出去 —— 那是上一轮已经踩过的坑。
    """
    config = tmp_path / "t.yaml"
    config.write_text(
        "project: {name: t, workspace: work}\n"
        'source: {kind: static_html, seeds: ["https://example.com/x?api_key=tok_ALIGN_1"]}\n'
        'http: {user_agent: "t@example.com"}\n',
        encoding="utf-8",
    )
    target = tmp_path / "plan.json"
    completed = subprocess.run(
        [sys.executable, "-m", "omnicrawler", "plan",
         "--config", str(config), "--output", str(target)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )
    assert completed.returncode == 0, completed.stderr[-600:]
    assert target.is_file(), "脱敏后的计划写不出去了"
    assert "tok_ALIGN_1" not in target.read_text(encoding="utf-8")
