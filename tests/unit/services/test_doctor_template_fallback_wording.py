r"""`doctor` 的 B-2 模板告警必须说出**真实落点**。

## 为什么

实测（最小 static 配置），`doctor` 报：

    B-2：以下模板 ID 在 catalog 中不存在（将按 fallback_mapping → **generic_html** 兜底）
    ：`cms/market/shopify-public`, `sites/market/crossref-works`, …（9 个）

而实测那 9 个 ID **恰好都在 `fallback_mapping` 里有条目**，且目标都是
**具体行业模板**，并不是 generic_html：

    cms/market/shopify-public  -> builtin:industries/ecommerce_products.yaml
    sites/market/crossref-works -> builtin:industries/academic_papers.yaml
    social/market/zhihu-topic   -> builtin:industries/forum_threads.yaml

★ **告诉用户一个错的落点，比不告诉更糟** —— 他会去改一个并不存在的问题。

## 修法

把告警拆成两条：

1. **有 fallback 目标** ⇒ 列出「ID → 目标」对照，并说明是具体行业模板；
2. **没有 fallback** ⇒ 才说「将落 generic_html」。

## 守卫（含反向断言）

- 告警不得说「那些具有 fallback 的 ID 会落 generic」；
- **反向对照**：告警里必须真的出现对应的目标模板名；
- **反向对照**：预检结论仍为 ok（改文案不该把它变成失败）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from tools.child_env import utf8_env

_REPO = Path(__file__).resolve().parents[3]


def _doctor(tmp_path: Path) -> str:
    config = tmp_path / "t.yaml"
    config.write_text(
        "project: {name: t, workspace: work}\n"
        'source: {kind: static_html, seeds: ["https://example.com/"]}\n'
        'http: {user_agent: "OmniCrawler/1.2.5 (+contact: a@b.c)"}\n',
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, "-m", "omnicrawler", "doctor",
         "--config", str(config), "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=str(_REPO), env=utf8_env(),
    )
    return completed.stdout


def test_fallback_targets_are_named(tmp_path: Path) -> None:
    """★ 告警必须拿出对应的目标模板名。"""
    stdout = _doctor(tmp_path)
    assert "fallback_mapping 有对应项" in stdout, stdout[:600]
    assert "ecommerce_products.yaml" in stdout, stdout[:600]


def test_does_not_claim_generic_for_resolvable_ids(tmp_path: Path) -> None:
    """★ 反向对照：不得把「有 fallback」说成「会落 generic」。"""
    stdout = _doctor(tmp_path)
    assert "fallback_mapping 也没有对应项" not in stdout, stdout[:600]


def test_doctor_still_reports_ok(tmp_path: Path) -> None:
    """★ 反向对照：改告警文案不得把预检变成失败。"""
    stdout = _doctor(tmp_path)
    assert '"ok": true' in stdout, stdout[:400]
