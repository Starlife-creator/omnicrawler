r"""发布工作流的资产挂载循环必须只上传**文件**。

## 实测失败（2026-12-03，发布 v1.2.6 时）

`release / finalize` 作业失败，日志末尾：

    已挂载: update-windows-standard.unsigned.json
    Post ".../releases/.../assets?...&name=whats-changed": read whats-changed: is a directory
    ##[error]Process completed with exit code 1.

★★ 13 个正式资产**已经挂完了**，却因为多一个目录失败 ——
用户看到的是「发布失败」，而实际上该发的都发了。GitHub Release 已创建、
13 个资产均已挂载，但工作流结论是红的。

## 根因

发布说明生成步骤为了放 `whats-changed.md` 而 `mkdir -p "$DIR/whats-changed"`，
而挂载循环是 `for f in *` + `case` 按**文件名**排除。目录名不在排除列表里，
于是被当成要上传的文件。

★ 判据：**这个循环的边界是「文件」，不是「目录名」。**
按名字逐个排除是永远追不上的写法 —— 下一个帮手目录会再次让它红。

## 修法（两层）

1. **源头上移走**：中间产物改放 `$RUNNER_TEMP/whats-changed`，
   不再落在于资产扫描面 `$DIR` 内；
2. **循环里再守一道**：`[ -f "$f" ] || continue` ——
   即使以后有别的目录混进来，也不会再让整个发布红掉。

## 守卫（含反向断言）

- 挂载循环必须含「只取文件」的守卫；
- **反向对照**：发布说明的中间目录必须在 `$DIR` **之外**；
- **反向对照**：既有的「停发不停建」排除必须保留（不能一刀切）。
"""

from __future__ import annotations

from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[3]
FINALIZE = PROJECT_ROOT / ".github" / "workflows" / "reusable-finalize-release.yml"


def _steps() -> list[dict]:
    data = yaml.safe_load(FINALIZE.read_text(encoding="utf-8"))
    return data["jobs"]["finalize"]["steps"]


def _step_by_name(fragment: str) -> dict:
    for step in _steps():
        if fragment in (step.get("name") or ""):
            return step
    raise AssertionError(f"finalize 里没有名字含「{fragment}」的步骤")


def test_mount_loop_only_uploads_regular_files() -> None:
    """★★ 挂载循环必须把非文件条目跳过。

    实测：一个 `whats-changed/` 目录让整个 `release / finalize` 红掉，
    而 13 个正式资产已经挂完了。
    """
    script = _step_by_name("挂载资产")["run"]
    assert '[ -f "$f" ]' in script, "挂载循环没有「只取文件」的守卫"


def test_publish_notes_intermediate_dir_is_outside_artifact_scan() -> None:
    """★ 反向对照：中间产物不得落在资产扫描面内。"""
    script = _step_by_name("组装发布说明")["run"]
    assert 'WHATS_DIR="$RUNNER_TEMP/whats-changed"' in script, (
        "中间目录仍在 $DIR 里 —— 下一次还会被当成资产上传"
    )
    assert 'WHATS_DIR="$DIR/whats-changed"' not in script, "中间目录不得放在资产扫描面内"


def test_full_edition_exclusion_still_works() -> None:
    """★ 反向对照：「停发不停建」的排除必须保留。"""
    script = _step_by_name("挂载资产")["run"]
    assert "OmniCrawler-*-Full.*|*-Portable-Full.*" in script, "Full 版排除被弄没了"
    assert "SKIPPED-*.txt|RELEASE_BODY.md" in script, "静默跳过清单被弄没了"
