"""`validate` 与 `plan` 对「什么算数据源入口」必须有同一个看法。

## 为什么

`core/config.validate_config()` 已经放行三类「入口不由 `source.seeds` 表达」的源类型：

- `redis` / `scrapy` —— 它们自带入口；
- `source.local_files` 非空的 `file` 类源。

而 `pipeline_ops/plan_compiler.compile_task_plan()` 仍按「没有 `seeds` = 没有入口」判红。
于是同一份配置两个命令结论**相反**（实测）：

    validate  ⇒ ok=True
    plan/run  ⇒ conflicts=["至少需要一个数据源入口"]

三个都中招：`file`+`local_files`、`redis`、`scrapy`。用户看到的就是
「校验说没问题，一跑就报没数据源」。

`core/config.py` 里已有一段注释记着这个坑的前一半（「实运行支持、校验不让过」），
修了校验那一侧，**漏了编译这一侧**。

## 修法

`_has_non_seed_entry(ir)`：与 `validate_config()` 的 `seedless` 口径一致。
（`source.kind` in `{redis, scrapy}`，或 `source.local_files` 非空数组。）

不看文件系统 —— 与校验层一致，只判形状；
路径合法性由 `sources/local_files.declared_files()` 在真正读取时判。

## 守卫（含反向断言）

- 三类无 seeds 但有入口的源 ⇒ **不得**报「至少需要一个数据源入口」；
- **反向对照**：`static_html` 无 seeds ⇒ 必须报（不能一律放行）；
- **反向对照**：`file` 无 local_files、或 `local_files: []` ⇒ 必须报（空数组不算入口）；
- **反向对照**：有 seeds 时不得误报。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from omnicrawler.pipeline_ops.plan_compiler import compile_task_plan
from omnicrawler.pipeline_ops.task_ir import TaskIR
from tools.child_env import utf8_env

_REPO = Path(__file__).resolve().parents[3]
_CONFLICT = "至少需要一个数据源入口"


def _conflicts(config: dict) -> list[str]:
    return list(compile_task_plan(TaskIR.from_config(config)).conflicts)


def test_local_files_counts_as_an_entry() -> None:
    """★ `file` 类源只给 `local_files`，就已经有入口了。"""
    conflicts = _conflicts({"source": {"kind": "file", "local_files": ["a.html"]}})
    assert _CONFLICT not in conflicts, conflicts


def test_redis_and_scrapy_count_as_entries() -> None:
    """★ 这两类自带入口，校验层早就放行了。"""
    for kind in ("redis", "scrapy"):
        conflicts = _conflicts({"source": {"kind": kind}})
        assert _CONFLICT not in conflicts, f"{kind}: {conflicts}"


def test_static_html_without_seeds_still_red() -> None:
    """★ 反向对照：真的没入口必须报 —— 不能一律放行。"""
    assert _CONFLICT in _conflicts({"source": {"kind": "static_html"}})


def test_file_without_local_files_still_red() -> None:
    """★ 反向対照：`file` 但什么都没给，仍然是空运行。"""
    assert _CONFLICT in _conflicts({"source": {"kind": "file"}})


def test_empty_local_files_list_is_not_an_entry() -> None:
    """★ 反向対照：空数组不算入口 —— 否则「选中 0 个」会被当成通过。"""
    assert _CONFLICT in _conflicts({"source": {"kind": "file", "local_files": []}})


def test_seeds_present_no_conflict() -> None:
    """★ 反向对照：有 seeds 时不得误报。"""
    conflicts = _conflicts({"source": {"kind": "static_html", "seeds": ["https://e.com/"]}})
    assert _CONFLICT not in conflicts, conflicts


def test_validate_and_plan_agree_on_the_same_config(tmp_path: Path) -> None:
    """★ 核心：**同一份配置**下，`validate` 说 ok 就不能让 `plan` 报没入口。

    这是实测级的对拍（真跑两个命令），而不是单元级的断言。
    """
    (tmp_path / "page.html").write_text("<html><body>hi</body></html>", encoding="utf-8")
    cfg = tmp_path / "t.yaml"
    cfg.write_text(
        "project: {name: t, workspace: work}\n"
        "source:\n"
        "  kind: file\n"
        '  local_files: ["page.html"]\n'
        'http: {user_agent: "t@example.com"}\n',
        encoding="utf-8",
    )
    commands = {}
    for name in ("validate", "plan"):
        completed = subprocess.run(
            [sys.executable, "-m", "omnicrawler", name,
             "--config", str(cfg), "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
        )
        commands[name] = json.loads(completed.stdout.strip())
    assert commands["validate"]["ok"] is True, commands["validate"]
    assert _CONFLICT not in (commands["plan"].get("conflicts") or []), (
        "校验说没问题，plan 却报没数据源"
    )


# ── 入口数不得只数 seeds ─────────────────────────


def _explanation(config: dict) -> str:
    return " ".join(compile_task_plan(TaskIR.from_config(config)).explanation)


def test_local_files_are_counted_as_entries() -> None:
    """★ 「从 N 个入口开始」不能只数 `seeds`。

    实测：`file` + `local_files: [a, b]` 的说明是「从 **0** 个入口开始」。
    「0 个入口」不仅不准，还会让人以为任务没配对。
    """
    text = _explanation({"source": {"kind": "file", "local_files": ["a.html", "b.html"]}})
    assert "2个本地文件" in text, text
    # ★ 钉「0 个入口」这个**碰巧短语**，不能用 `"0个" not in text`：
    #   那会把「最多处理**100**个页面」里的 `0个` 也算进去（实测踩到）。
    assert "0个入口" not in text, text


def test_redis_does_not_claim_zero_entries() -> None:
    """★ redis 自带入口 —— 不能说「0 个入口」。"""
    text = _explanation({"source": {"kind": "redis"}})
    assert "0个入口" not in text, text
    assert "redis" in text, text


def test_seed_count_unchanged() -> None:
    """★ 反向对照：有 seeds 时说明仍按 seeds 数。"""
    text = _explanation({"source": {"kind": "static_html", "seeds": ["https://e.com/"]}})
    assert "1个入口" in text, text
