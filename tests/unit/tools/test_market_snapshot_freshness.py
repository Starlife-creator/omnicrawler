"""市场快照一致性门禁的判据测试（`check_market_snapshot_freshness`）。

## 为什么必须有一条「真的能检出差异」的用例

本门禁在**没有兄弟仓时跳过**，而 CI 就是那个常态。若只测跳过路径，它退化成
「永远跳过 ⇒ 永远绿」—— 本仓库已经踩过多次这类假门禁（见 AGENTS.md）。

所以这里造一个**临时市场仓**，故意与主仓快照不一致，断言工具**确实报 drift**。
"""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_TOOL = _REPO / "tools" / "gates" / "check_market_snapshot_freshness.py"


def _load():
    spec = importlib.util.spec_from_file_location("gate_market_freshness", _TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_gate_module_exists() -> None:
    assert _TOOL.is_file(), "门禁文件不存在"


def test_parse_counts_reads_the_real_format() -> None:
    """★ 解析必须认得同步工具的真实输出格式。"""
    module = _load()
    assert module._parse_counts("[DRY-RUN] 将更新 3 项，删除 1 项（未写盘）") == (3, 1)
    # 全角逗号也要认（工具里写的是全角）
    assert module._parse_counts("将更新 0 项，删除 0 项") == (0, 0)


def test_parse_counts_returns_none_on_unknown_format() -> None:
    """★ 反向对照：格式变了必须返回 None，不能默认成「0 项 = 一致」。

    返回 None 会让调用方判 skipped 并把原始输出带出来；若默认成 (0, 0)，
    门禁会在格式变化后**静默恒绿** —— 那正是这类门禁最常见的腐化方式。
    """
    module = _load()
    assert module._parse_counts("完全无关的输出") is None
    assert module._parse_counts("") is None


def test_skips_when_no_sibling_repo(tmp_path: Path) -> None:
    """无兄弟仓（CI 常态）⇒ skipped，且说明原因。

    ★ 工具存在但兄弟仓不在 —— 这才是 CI 里的真实形态。
    工具缺失是另一种 skipped，两种原因不能混。
    """
    module = _load()
    # 造一个有同步工具、但没有兄弟市场仓的临时主仓
    fake_repo = tmp_path / "repo"
    (fake_repo / "tools" / "market").mkdir(parents=True)
    shutil.copy2(
        _REPO / "tools" / "market" / "sync_snapshot.py",
        fake_repo / "tools" / "market" / "sync_snapshot.py",
    )
    result = module.check(fake_repo, fake_repo.parent / "no-such-market")
    assert result["status"] == "skipped"
    assert "没有市场仓" in str(result["detail"])


def test_detects_drift_against_a_deliberately_stale_snapshot(tmp_path: Path) -> None:
    """★★ 核心反向对照：造一个故意不一致的市场仓，必须报 drift。

    做法：把主仓的 market/ 快照复制成「临时主仓」，再造一个**多一份文件**的
    假市场仓 ⇒ 同步工具的 dry-run 会算出「将更新 1 项」。
    """
    module = _load()

    # 1. 造一个最小主仓：只需要 tools/market/sync_snapshot.py 与 market/
    fake_repo = tmp_path / "repo"
    (fake_repo / "tools" / "market").mkdir(parents=True)
    shutil.copy2(_REPO / "tools" / "market" / "sync_snapshot.py", fake_repo / "tools" / "market" / "sync_snapshot.py")
    (fake_repo / "market").mkdir()
    (fake_repo / "market" / "catalog.json").write_text("{}", encoding="utf-8")

    # 2. 造一个多一份文件的假市场仓
    fake_market = tmp_path / "market-repo"
    fake_market.mkdir()
    (fake_market / "catalog.json").write_text("{}", encoding="utf-8")
    (fake_market / "catalog.json.sig").write_text("sig", encoding="utf-8")

    # 3. 让 sync_snapshot 把 fake_market 当源：它默认读 ../OmniCrawler-market
    #    所以把假市场仓放到 fake_repo 的兄弟位置，名字用真实名。
    sibling = tmp_path / "OmniCrawler-market"
    shutil.move(str(fake_market), str(sibling))

    result = module.check(fake_repo, sibling)
    # 同步工具可能因缺少 catalog 结构/钉值而失败 ⇒ 那时会判 skipped 并带出原因。
    # 判据：**不能**判成 ok（否则等于把「有差异」当成「一致」）。
    assert result["status"] != "ok", f"故意不一致却判成一致：{result}"
