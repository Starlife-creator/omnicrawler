"""脚手架**不得**替调用方猜 `provides`：这条曾经坑了 30 个组件。

## 事故（2026-11-30 追查）

用户问「为什么组件的 provides 都被默认填成 ocr.」，追下去是**三层断裂叠加**：

| 层 | 位置 | 问题 |
|---|---|---|
| 1 | `gen_component_recipe.build_recipe` | `"provides": [f"ocr.{id}"]` 硬编码 |
| 2 | `new_component --category` | 默认 `"ocr"` |
| 3 | 没有 `--provides` | 调用方**无法**指定能力域 |

三层互相印证，于是无论生成什么组件都落到 `ocr.*`。后果不是名字难看：
主仓 `capability_slots` 按**域前缀**建槽，每个非 OCR 组件都和真 OCR 引擎
抢同一个 `ocr` 槽位。CI 上内置引擎不可用时 `slot("ocr").active()`
**真的选中过** `convert-markdown`（一个根本不做 OCR 的东西）。

## 判据（每条都能反向触发）

1. `build_recipe` **没有** `provides` 参数时抛错，而不是产出一份带 `ocr.` 的配方；
2. `build_recipe` 产出里 `provides` 就是传进去的那个，**不追加、不替换**；
3. `gen_component_recipe` 命令行缺 `--provides` 时退出码非 0；
4. `new_component` 的 `--category` 是**必填**（无默认值）；
5. `new_component` 拒绝「非 OCR 引擎声明 `ocr.*`」，且错误信息里点明保留前缀。

**反向断言**：把 `build_recipe` 的 `if not provides: raise` 删掉，
本文件 `test_build_recipe_rejects_missing_provides` 必红；
把 `--category` 的 `required=True` 改回 `default="ocr"`，
`test_new_component_category_is_required` 必红。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.child_env import utf8_env  # noqa: E402
from tools.market.gen_component_recipe import build_recipe  # noqa: E402

_PY = _ROOT / ".venv" / "Scripts" / "python.exe"
_PYTHON = str(_PY) if _PY.is_file() else sys.executable


def _build(**overrides):
    kwargs = dict(
        package="demo",
        component_id="demo",
        kind="wheel-pack",
        platforms=["linux"],
        architectures=["x86_64"],
        engine="generic",
        module="demo",
        description="demo",
        provides=["convert.table"],
    )
    kwargs.update(overrides)
    return build_recipe(**kwargs)


def test_build_recipe_rejects_missing_provides() -> None:
    """★ 核心：没有 provides 就报错，**不许**悄悄填 ocr.<id>。"""
    with pytest.raises(SystemExit) as excinfo:
        _build(provides=[])
    message = str(excinfo.value)
    assert "provides" in message
    # 报错必须说清「为什么没有默认值」，否则下一个人还会想加回去
    assert "ocr." in message


def test_build_recipe_uses_given_provides_verbatim() -> None:
    """传什么就是什么 —— 不追加 ocr.、不改大小写、不排序。"""
    recipe = _build(provides=["convert.table", "convert.roman"])
    assert recipe["provides"] == ["convert.table", "convert.roman"]
    assert not any(cap.startswith("ocr.") for cap in recipe["provides"])


def test_build_recipe_never_emits_ocr_for_non_ocr_id() -> None:
    """非 OCR 组件的 id 绝不能凭空得到 ocr.*（历史默认值的具体形状）。"""
    recipe = _build(component_id="format-table", provides=["convert.table"])
    assert recipe["provides"] == ["convert.table"]


def test_generator_cli_requires_provides(tmp_path: Path) -> None:
    """命令行缺 --provides 必须非 0 退出。反向：加回默认值 ⇒ 这里会变成 0。"""
    result = subprocess.run(
        [
            _PYTHON,
            str(_ROOT / "tools" / "market" / "gen_component_recipe.py"),
            "urllib3",
            "--id", "probe-no-provides",
            "--module", "urllib3",
            "--out", str(tmp_path),
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=utf8_env(),
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "--provides" in (result.stdout + result.stderr)


def test_new_component_category_is_required(tmp_path: Path) -> None:
    """`--category` 必须是必填 —— 历史默认值 "ocr" 让所有新组件都落进 ocr/。"""
    result = subprocess.run(
        [
            _PYTHON,
            str(_ROOT / "tools" / "market" / "new_component.py"),
            "--package", "urllib3",
            "--id", "probe-no-category",
            "--module", "urllib3",
            "--provides", "convert.table",
            "--market", str(tmp_path),
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=utf8_env(),
    )
    assert result.returncode != 0
    assert "--category" in (result.stdout + result.stderr)


def test_new_component_rejects_ocr_prefix_for_non_ocr_engine(tmp_path: Path) -> None:
    """非 OCR 引擎声明 ocr.* 要在**动手之前**被拦住（不是等门禁事后判红）。"""
    result = subprocess.run(
        [
            _PYTHON,
            str(_ROOT / "tools" / "market" / "new_component.py"),
            "--package", "urllib3",
            "--id", "my-parser",
            "--module", "urllib3",
            "--category", "extract",
            "--provides", "ocr.urllib3",
            "--market", str(tmp_path),
            "--dry-run",
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=utf8_env(),
    )
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "保留前缀" in combined
    assert "my-parser" in combined


def test_real_ocr_engine_may_still_declare_ocr_prefix(tmp_path: Path) -> None:
    """正方向：真 OCR 引擎**仍然**可以声明 ocr.*（守卫不能把正路也堵了）。"""
    result = subprocess.run(
        [
            _PYTHON,
            str(_ROOT / "tools" / "market" / "new_component.py"),
            "--package", "demo-pkg",
            "--id", "ocr-paddle",
            "--module", "paddle",
            "--category", "ocr",
            "--provides", "ocr.paddle",
            "--market", str(tmp_path),
            "--dry-run",
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=utf8_env(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
