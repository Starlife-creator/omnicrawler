"""Read-only component sizing. All size changes below are to temporary declarations."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.cli import _handlers
from omnicrawler.services.component_install import (
    RecipeInstallError,
    describe_recipe,
    estimate_installed_bytes,
)
from omnicrawler.services.component_recipe import current_platform, recipe_digest

_RECIPE = Path(__file__).resolve().parents[3] / "market/components/ocr/tesseract-chi-sim/recipe.json"
_MIB = 1024 * 1024


def _preview(recipe: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> str:
    component_root = tmp_path / "components"
    _handlers._run_component_recipe(argparse.Namespace(
        action="install-recipe", recipe=str(recipe), component_root=str(component_root), download=False,
    ))
    assert not component_root.exists()
    return capsys.readouterr().out


def test_bundled_raw_recipe_preserves_bytes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = _RECIPE.read_bytes()
    recipe = json.loads(before)
    size = recipe["artifacts"][0]["size"]
    plan = describe_recipe(_RECIPE)
    assert plan["estimated_installed_bytes"] == plan["declared_total_bytes"] == size
    assert plan["declared_raw_bytes"] == size
    assert plan["recipe_digest"] == recipe_digest(recipe)
    text = _preview(_RECIPE, tmp_path, capsys)
    assert "下载量：" in text and "磁盘占用：" in text and "MiB" in text
    assert text.count(f"{size} 字节") >= 2 and "估算下限" in text and "未做任何下载" in text
    assert _RECIPE.read_bytes() == before


@pytest.mark.parametrize("size", [1, _MIB - 1, _MIB, _MIB + 1, 2469156, 2**53 + 1])
def test_raw_estimate_not_truncated_or_inflated(size: int) -> None:
    assert estimate_installed_bytes({"artifacts": [{"format": "raw", "size": size}]}, size) == size


def _raw(size: int | None, **fields: Any) -> dict[str, Any]:
    item = json.loads(_RECIPE.read_bytes())["artifacts"][0]
    item.update(fields)
    if size is None:
        item.pop("size")
    else:
        item["size"] = size
    return item


def _write(tmp_path: Path, *items: dict[str, Any]) -> Path:
    recipe = json.loads(_RECIPE.read_bytes())
    recipe["artifacts"] = items
    targets = {target for item in items for target in item.get("platforms", [])}
    if targets:
        recipe["platforms"] = sorted(targets)
    path = tmp_path / "recipe.json"
    path.write_text(json.dumps(recipe), encoding="utf-8")
    return path


def test_selected_sizes_only_and_mixed_archives(tmp_path: Path) -> None:
    other = "linux" if current_platform() == "windows" else "windows"
    raw = _raw(13)
    archive = _raw(2 * _MIB, format="zip", platforms=[current_platform()])
    archive.pop("filename")
    excluded = [_raw(21 * _MIB, platforms=[other]), _raw(None, platforms=[other])]
    plan = describe_recipe(_write(tmp_path, raw, archive, *excluded))
    assert len(plan["artifacts"]) == 2 and plan["declared_total_bytes"] == 2 * _MIB + 13
    assert plan["declared_raw_bytes"] == 13
    assert plan["estimated_installed_bytes"] == 4 * _MIB
    archive_plan = describe_recipe(_write(tmp_path, archive, *excluded))
    assert archive_plan["estimated_installed_bytes"] == 4 * _MIB
    assert "declared_raw_bytes" not in archive_plan


def test_small_files_and_incomplete_sizes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write(tmp_path, _raw(7), _raw(11, filename="second.bin"))
    plan = describe_recipe(path)
    assert plan["declared_raw_bytes"] == plan["estimated_installed_bytes"] == 18
    text = _preview(path, tmp_path, capsys)
    assert "18 字节" in text and "0 MiB" not in text
    for items in ((_raw(None),), (_raw(None), _raw(11, filename="second.bin"))):
        path = _write(tmp_path, *items)
        plan = describe_recipe(path)
        assert plan["declared_total_bytes"] is None and plan["estimated_installed_bytes"] is None
        assert plan.get("declared_raw_bytes") == (11 if len(items) == 2 else None)
        text = _preview(path, tmp_path, capsys)
        assert "下载量：未知" in text and "磁盘占用：未知" in text and "0 MiB" not in text


@pytest.mark.parametrize("size", [-1, True, 1.25, "256"])
def test_invalid_sizes_still_refused(tmp_path: Path, size: Any) -> None:
    with pytest.raises(RecipeInstallError, match="size"):
        describe_recipe(_write(tmp_path, _raw(size)))


def test_small_zip_preview_is_not_exact_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("tessdata/chi_sim.traineddata", b"Y" * 16384)
    data = buffer.getvalue()
    item = {
        "format": "zip", "size": len(data), "url": "https://example.invalid/example.zip",
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    path = _write(tmp_path, item)
    plan = describe_recipe(path)
    assert 0 < plan["declared_total_bytes"] == len(data) < _MIB // 2
    assert plan["estimated_installed_bytes"] == 0  # Legacy whole-MiB estimate, not a measured zero.
    text = _preview(path, tmp_path, capsys)
    assert f"{len(data)} 字节" in text
    assert "估算值不足 1 MiB" in text and "实际占用未知" in text
    assert "0 字节" not in next(line for line in text.splitlines() if "磁盘占用：" in line)


def test_archive_estimate_not_a_byte_count(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    item = _raw(2 * _MIB, format="zip")
    item.pop("filename")
    text = _preview(_write(tmp_path, item), tmp_path, capsys)
    disk = next(line for line in text.splitlines() if "磁盘占用：" in line)
    assert "4 MiB" in disk and "估算" in disk and "字节" not in disk


def test_declared_input_is_not_deduplicated(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write(tmp_path, _raw(132), _raw(132))
    assert describe_recipe(path)["declared_raw_bytes"] == 264
    text = _preview(path, tmp_path, capsys)
    assert "264 字节" in text and "按声明逐项累计" in text and "非实测占用" in text
