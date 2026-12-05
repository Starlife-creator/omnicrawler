"""B2-2：宿主操作名清单的三处副本必须逐项相等（跨仓守卫）。

## 为什么需要

「宿主按 plugin_types 会发什么操作名」这件事现在有三份落盘：

| 位置 | 用途 |
|---|---|
| 主仓 ``plugin_subprocess_adapter.HOST_OPERATION_BY_PLUGIN_TYPE`` | **真源**，且被 ``test_every_mapped_operation_is_actually_sent_by_an_adapter`` 锁在 adapter 的真实调用字面量上 |
| 市场仓 ``catalog_lib.common.HOST_OPERATION_BY_PLUGIN_TYPE`` | catalog 生成时的判据 |
| 市场仓 ``validate_submission.HOST_OPERATION_BY_PLUGIN_TYPE`` | 投稿时的判据 |

市场仓不能 import 主仓（CI 只 checkout 市场仓），所以**必须**各留一份 ——
但「各留一份」就是漂移的温床：主仓改了操作名、市场仓忘了改，结果是
「投稿器放行的插件在 catalog 生成时被拒」（或反之），症状都不指向根因。

本文件在**主仓**断言三处逐项相等（不是包含、不是交集）。市场仓缺席时整组跳过
（两仓同级约定，与 ``test_branding_cross_repo`` 一致）。

## 判据边界

- **空集合判红**：任一侧为空都会让相等断言恒真。
- 只比「键集合」与「每键的操作名集合」，不比顺序（顺序不是契约的一部分）。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from omnicrawler.plugins.plugin_subprocess_adapter import HOST_OPERATION_BY_PLUGIN_TYPE

REPO_ROOT = Path(__file__).resolve().parents[3]
MARKET_ROOT = REPO_ROOT.parent / "OmniCrawler-market"
MARKET_COMMON = MARKET_ROOT / "tools" / "catalog_lib" / "common.py"
MARKET_SUBMISSION = MARKET_ROOT / "tools" / "validate_submission.py"

pytestmark = pytest.mark.skipif(
    not (MARKET_COMMON.is_file() and MARKET_SUBMISSION.is_file()),
    reason="市场仓未 clone（两仓同级约定）",
)

#: 市场仓副本里清单的变量名（两处同名）。
_NAME = "HOST_OPERATION_BY_PLUGIN_TYPE"


def _literal_dict(path: Path, name: str) -> dict[str, tuple[str, ...]]:
    """静态读出 ``name = {...}`` 的字面量（不执行市场仓代码）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        # ★ 必须同时认 ``X = {...}``（Assign）与 ``X: dict[...] = {...}``（AnnAssign）——
        #   三处副本都用了带注解的形态，只认前者会让本守卫**找不到清单而恒失败**，
        #   或者（更糟）在有人改成无注解形态时静默通过。
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == name for t in targets):
            continue
        if node.value is None:
            continue
        try:
            value = ast.literal_eval(node.value)
        except (ValueError, TypeError) as exc:  # pragma: no cover - 漂移时才有意义
            pytest.fail(f"{path.name} 的 {name} 不是静态字面量: {exc}")
        if not isinstance(value, dict):  # pragma: no cover
            pytest.fail(f"{path.name} 的 {name} 不是映射")
        return {str(k): tuple(str(v) for v in vs) for k, vs in value.items()}
    pytest.fail(f"{path.name} 里找不到 {name}")


def _normalized(mapping: dict[str, tuple[str, ...]]) -> dict[str, frozenset[str]]:
    return {key: frozenset(values) for key, values in mapping.items()}


def test_host_source_of_truth_is_not_empty() -> None:
    """空表会让下面两条相等断言恒真 —— 必须判红。"""
    assert HOST_OPERATION_BY_PLUGIN_TYPE, "主仓真源为空"
    for plugin_type, operations in HOST_OPERATION_BY_PLUGIN_TYPE.items():
        assert operations, f"{plugin_type} 的操作名列表为空"


@pytest.mark.parametrize(
    "path",
    [pytest.param(MARKET_COMMON, id="catalog_common"), pytest.param(MARKET_SUBMISSION, id="submission")],
)
def test_market_copy_matches_host_source_of_truth(path: Path) -> None:
    """市场侧副本必须与主仓真源逐项相等（键集合 + 每键的操作名集合）。"""
    market = _normalized(_literal_dict(path, _NAME))
    host = _normalized(HOST_OPERATION_BY_PLUGIN_TYPE)
    assert market, f"{path.name} 的清单为空 —— 空集合不是通过"
    assert set(market) == set(host), (
        f"{path.name} 与主仓真源的键集合不一致："
        f"仅市场={sorted(set(market) - set(host))}，仅主仓={sorted(set(host) - set(market))}"
    )
    drift = [key for key in host if market[key] != host[key]]
    assert not drift, (
        f"{path.name} 这些类型的操作名与主仓真源不一致: {drift}。"
        f"主仓={ {k: sorted(host[k]) for k in drift} }，"
        f"市场={ {k: sorted(market[k]) for k in drift} }"
    )
