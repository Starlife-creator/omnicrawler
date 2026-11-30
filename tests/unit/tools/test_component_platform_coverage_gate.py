"""`check_component_platform_coverage` 门禁：**构件 ⊆ 声明** 也必须成立。

## 它守什么（2026-11-30 实测发现的真实缺陷）

既有判据 `check_component_recipes` 只查一个方向：

> 「声明了支持 macOS，就必须有 macOS 构件」—— 声明 ⊆ 构件。

**反方向没人查**：「构件本来就支持 macOS，却没声明 macOS」—— 构件 ⊆ 声明。

后果是可验证的：36 个组件里 **17 个**是纯 Python 轮子
（`py3-none-any.whl`，任何平台任何架构都能装），但 `platforms`
只写了 `["linux", "windows"]`。实测：

    artifacts_for_platform(recipe, "macos") -> 0 个构件

⇒ **Mac 用户在市场上装不了这些组件**，而它们明明能跑。

## 判据（每条都能反向触发）

1. 纯 Python 轮子（`-none-any.whl`）组件必须声明 `windows/linux/macos` 三者；
2. 有平台专属轮子的组件不在本门禁范围（由 `check_component_recipes` 负责）；
3. 非 `wheel-pack`（data / native）不在本门禁范围；
4. 扫到 0 份配方判红（空集合不是通过）。

**反向断言**：把某个纯 Python 组件的 `platforms` 去掉 `macos`，
`test_real_market_passes` 必红。
"""

from __future__ import annotations

import json
from pathlib import Path

from tools.gates.check_component_platform_coverage import (
    _ALL_PLATFORMS,
    main,
    market_root,
    violations,
)


def _recipe(
    tmp_path: Path,
    component_id: str,
    *,
    kind: str = "wheel-pack",
    filenames: list[str],
    platforms: list[str],
) -> Path:
    directory = tmp_path / "components" / "cat" / component_id
    directory.mkdir(parents=True)
    path = directory / "recipe.json"
    path.write_text(
        json.dumps(
            {
                "id": component_id,
                "kind": kind,
                "platforms": platforms,
                "artifacts": [
                    {"url": f"https://example.invalid/{name}", "sha256": "0" * 64}
                    for name in filenames
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


def test_pure_python_covering_all_platforms_passes(tmp_path: Path) -> None:
    path = _recipe(
        tmp_path, "roman",
        filenames=["roman-5.2-py3-none-any.whl"],
        platforms=list(_ALL_PLATFORMS),
    )
    assert violations([path]) == []


def test_pure_python_missing_macos_is_red(tmp_path: Path) -> None:
    """★ 核心：纯 Python 轮子缺 macos ⇒ 红（Mac 用户装不了）。"""
    path = _recipe(
        tmp_path, "roman",
        filenames=["roman-5.2-py3-none-any.whl"],
        platforms=["windows", "linux"],
    )
    problems = violations([path])
    assert len(problems) == 1
    assert "macos" in problems[0]
    assert "纯 Python" in problems[0]


def test_pure_python_missing_several_platforms_lists_all(tmp_path: Path) -> None:
    path = _recipe(
        tmp_path, "demo",
        filenames=["demo-1.0-py3-none-any.whl"],
        platforms=["windows"],
    )
    problems = violations([path])
    assert problems and "linux" in problems[0] and "macos" in problems[0]


def test_platform_specific_wheels_are_out_of_scope(tmp_path: Path) -> None:
    """有平台专属轮子 ⇒ 本门禁不管（交给 check_component_recipes）。"""
    path = _recipe(
        tmp_path, "native-demo",
        filenames=["demo-1.0-cp313-cp313-win_amd64.whl"],
        platforms=["windows"],
    )
    assert violations([path]) == []


def test_non_wheelpack_kinds_are_out_of_scope(tmp_path: Path) -> None:
    """data / native 组件的平台判据不同，不该被本门禁误判。

    ★ 注意：本门禁有「扫到 0 个 wheel-pack 判红」的防恒真规则，
    所以这里必须**同时**给一个合规的 wheel-pack 组件 —— 否则会撞上那条规则
    而不是在验证「data 组件被跳过」。
    """
    data_recipe = _recipe(
        tmp_path, "chi-sim", kind="data",
        filenames=["chi_sim.traineddata"],
        platforms=["windows"],
    )
    good = _recipe(
        tmp_path, "roman",
        filenames=["roman-5.2-py3-none-any.whl"],
        platforms=list(_ALL_PLATFORMS),
    )
    # data 组件被跳过；唯一被检查的 wheel-pack 合规 ⇒ 无违规
    assert violations([data_recipe, good]) == []


def test_no_artifacts_is_reported(tmp_path: Path) -> None:
    directory = tmp_path / "components" / "cat" / "empty"
    directory.mkdir(parents=True)
    path = directory / "recipe.json"
    path.write_text(
        json.dumps({"id": "empty", "kind": "wheel-pack", "platforms": [], "artifacts": []}),
        encoding="utf-8",
    )
    problems = violations([path])
    assert problems and "没有构件" in problems[0]


def test_empty_recipe_list_is_red() -> None:
    """★ 空集合判红：扫到 0 份配方时「没有违规」是恒真的假象。"""
    problems = violations([])
    assert problems and "空集合不是通过" in problems[0]


def test_real_market_passes() -> None:
    """端到端：真实市场仓应当通过（没有市场 checkout 时 skip）。

    **反向断言**：把任一纯 Python 组件的 `platforms` 去掉 `macos`，本测试红。
    """
    import pytest

    if not market_root().is_dir():
        pytest.skip("没有市场 checkout")
    assert main([]) == 0
