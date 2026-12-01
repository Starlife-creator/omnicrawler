"""离线市场快照必须**带签名** —— 否则兜底路径从设计上就不可能成功。

## 事故（2026-12-01，用户装 1.2.2 便携包实测）

用户反馈「找不到市场 / 市场页空白」。根因两层：

1. 主仓 ``market/`` 只有 ``catalog.json``、**没有 ``catalog.json.sig``**；
   ``fetch_catalog_verified()`` 取不到签名就 fail-closed 抛 ``PermissionError``；
2. 聚合路径的兜底源只有 ``../OmniCrawler-market``（开发态同级目录），
   便携包用户机器上不存在 ⇒ 断网时「全部索引都不可用」。

本文件守第 1 层的**同步清单**：``SYNC_ITEMS`` 必须包含签名文件。
（第 2 层由 ``test_plugin_market_workers_fallback.py` 守。）
"""

from __future__ import annotations

from tools.market import sync_snapshot


def test_sync_items_include_catalog_signature() -> None:
    """快照必须带 ``catalog.json.sig``：没有它，离线市场 100% 不可用。

    这一条是**清单级**判据：``sync_snapshot`` 是主仓 ``market/`` 的唯一生成入口，
    它漏了什么，出包就会少什么。比「事后检查包里有没有」更早、更便宜。
    """
    assert "catalog.json" in sync_snapshot.SYNC_ITEMS
    assert "catalog.json.sig" in sync_snapshot.SYNC_ITEMS, (
        "SYNC_ITEMS 漏了 catalog.json.sig —— 快照将无法验签，"
        "断网时市场页必然空白（1.2.2 实测）"
    )


def test_repo_snapshot_has_a_verifiable_signature() -> None:
    """仓库里现存的快照必须**真的能验过**，而不只是文件存在。

    「文件存在」和「验签能过」是两件事：签名文件为空、或与 catalog 不匹配，
    都会让 ``fetch_catalog_verified`` fail-closed。
    """
    from pathlib import Path

    from omnicrawler.plugins.market_client import fetch_catalog_verified

    repo = Path(__file__).resolve().parents[3]
    market = repo / "market"
    trust = repo / "configs" / "plugin_trust.pub.pem"
    if not (market / "catalog.json").is_file():
        import pytest

        pytest.skip("仓库没有内置市场快照（例如精简检出）")
    assert (market / "catalog.json.sig").is_file(), "快照缺签名文件"
    assert (market / "catalog.json.sig").stat().st_size > 0, "签名文件是空的"
    catalog = fetch_catalog_verified(str(market), str(trust))
    assert catalog.get("plugins"), "快照里没有任何插件条目"
