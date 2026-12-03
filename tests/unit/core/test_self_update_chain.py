r"""自更新链路的三个断点（实测后修复，各配反向断言）。

## 三个断点

1. **信任根在便携布局下找不到**：只查 `self.root`，而便携包没有
   `pyproject.toml` ⇒ `config.root` 回退到配置文件所在目录（如 `work/`）
   ⇒ 信任根 EMPTY ⇒ 自更新永远「已禁用」。
2. **发布流程不检查签名清单**：CI 只产 `update-*.unsigned.json`，而客户端
   缺 `signature` 字段时一律拒绝 ⇒发布显示成功、用户永远检不到更新。
3. **GUI 入口不可发现**：「检查更新」只在托盘右键 + 帮助菜单，且
   **必须先加载任务配置**才能用。

## 守卫

- 信任根必须在两个基点下都能找到（`self.root` 与 `application_dir()`）；
- **反向对照**：两处都没有时必须返回空串（fail-closed，不降级）；
- 发布工作流必须对未签名清单报错；
- **反向对照**：该步骤不得伪造签名（不许出现写 `signature` 字段的动作）；
- `设置` 菜单必须有「检查更新」，且**不得要求先加载任务配置**。
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _write_config(directory: Path, name: str = "task.yaml") -> Path:
    config = directory / name
    config.write_text(
        "project: {name: t, workspace: work}\n"
        'source: {kind: static_html, seeds: ["https://example.com/"]}\n'
        'http: {user_agent: "OmniCrawler/1.2.6"}\n',
        encoding="utf-8",
    )
    return config


def test_trust_root_found_via_application_dir(monkeypatch) -> None:
    """★★ 便携布局：配置在应用目录子目录下也要能找到信任根。"""
    from omnicrawler.core import runtime_paths
    from omnicrawler.core.config import load_config

    tmp = Path(tempfile.mkdtemp())
    try:
        app = tmp / "App"
        (app / "configs").mkdir(parents=True)
        (app / "work").mkdir()
        shutil.copyfile(
            PROJECT_ROOT / "configs" / "update_trust.pub.pem",
            app / "configs" / "update_trust.pub.pem",
        )
        config_path = _write_config(app / "work")
        # 指向应用目录（没有 pyproject.toml）
        monkeypatch.setattr(runtime_paths, "application_dir", lambda: app)
        loaded = load_config(config_path)
        assert loaded.update_trust_public_key, (
            "便携布局下信任根为空 ⇒ 自更新会永远被判为禁用"
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_trust_root_empty_when_nothing_exists(monkeypatch) -> None:
    """★ 反向对照：两个基点都没有 ⇒ 必须回空串（fail-closed）。"""
    from omnicrawler.core import runtime_paths
    from omnicrawler.core.config import load_config

    tmp = Path(tempfile.mkdtemp())
    try:
        bare = tmp / "Bare"
        (bare / "work").mkdir(parents=True)
        config_path = _write_config(bare / "work")
        monkeypatch.setattr(runtime_paths, "application_dir", lambda: tmp / "Nowhere")
        loaded = load_config(config_path)
        assert loaded.update_trust_public_key == "", (
            "两处都没有信任根时必须回空串 —— 不能降级成不校验"
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_release_workflow_fails_on_unsigned_manifest() -> None:
    """★★ 发布工作流必须对未签名清单报错。"""
    workflow = PROJECT_ROOT / ".github" / "workflows" / "reusable-finalize-release.yml"
    data = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    steps = data["jobs"]["finalize"]["steps"]
    matched = [s for s in steps if "签名状态" in str(s.get("name", ""))]
    assert matched, "finalize 里没有「自更新清单签名状态」步骤"
    script = matched[0]["run"]
    assert "exit 1" in script, "未签名时必须以非 0 退出"
    # ★ 反向：不得伪造签名
    assert "signature" not in script.lower() or "sign_update_manifest" in script, (
        "该步骤不得自己写 signature 字段 —— 密钥不在 CI 里"
    )


def test_settings_menu_has_update_entry() -> None:
    """★ 「检查更新」必须在设置菜单（不只在帮助菜单）。"""
    source = (PROJECT_ROOT / "src" / "omnicrawler" / "gui" / "delegates" / "menu.py").read_text(
        encoding="utf-8"
    )
    settings_start = source.index('settings_menu = menubar.addMenu')
    help_start = source.index('help_menu = menubar.addMenu')
    settings_block = source[settings_start:help_start]
    assert "检查更新" in settings_block, "设置菜单里没有「检查更新」"


def test_gui_update_check_does_not_require_loaded_config() -> None:
    """★ 检查更新不应要求先加载任务配置。"""
    source = (PROJECT_ROOT / "src" / "omnicrawler" / "gui" / "delegates" / "chrome.py").read_text(
        encoding="utf-8"
    )
    assert "_update_check_config_path" in source, "没有“未加载配置时的兜底路径”"
    # ★ 反向：不得因为没配置就直接 return
    assert "未加载任务配置，无法检查更新" not in source, (
        "仍在因「未加载配置」直接拒绝检查更新"
    )
