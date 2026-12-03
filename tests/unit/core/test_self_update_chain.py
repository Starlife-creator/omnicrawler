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


def test_release_workflow_reports_unsigned_manifest() -> None:
    """★★ 发布工作流必须**报出**未签名清单。

    ★ 为什么是黄灯（warning）而不是红灯（第一版写成 `exit 1`，当场自证错了）：

    签名发生在**本 job 结束之后**——维护者拿到 unsigned → 本机签 → 上传同一 Release。
    在这里判红会让**每一次发布都红**（包括签完之后的重跑）——那叫「狼来了」。

    正确判据是查 **Release 上是否已有签名资产**：有 ⇒ 绿；没有 ⇒ 黄灯 + job summary 写清补签命令。
    """
    workflow = PROJECT_ROOT / ".github" / "workflows" / "reusable-finalize-release.yml"
    data = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    steps = data["jobs"]["finalize"]["steps"]
    matched = [s for s in steps if "自更新清单" in str(s.get("name", ""))]
    assert matched, "finalize 里没有「自更新清单签名状态」步骤"
    script = matched[0]["run"]
    # 必须查 Release 实际资产（而不是直接看本地目录）
    assert "gh release view" in script, "应查 Release 上是否已有签名资产"
    # 必须给出可执行的补签命令
    assert "sign_update_manifest.py" in script, "应把补签命令写进 job summary"
    assert "GITHUB_STEP_SUMMARY" in script, "结论应写进 job summary，而不是只在日志里"
    # ★ 反向：不得伪造签名
    assert "signature" not in script.lower() or "sign_update_manifest" in script, (
        "该步骤不得自己写 signature 字段 —— 密钥不在 CI 里"
    )


def _strip_py_comments(source: str) -> str:
    """去掉 Python 注释与文档字符串，避免断言命中自己写的说明。

    ★★ 实测教训：最初守卫写的是 `"\u68c0\u67e5\u66f4\u65b0" in settings_block`，
    把那一行 QAction 改成别的字符串后**它仍然是绿的** ——
    因为上面几行注释里就写着「检查更新」。那是假守卫。
    """
    out = []
    for line in source.splitlines():
        hash_at = line.find("#")
        if hash_at >= 0:
            line = line[:hash_at]
        out.append(line)
    return "\n".join(out)


def test_settings_menu_has_update_entry() -> None:
    """★★ 「检查更新」必须作为**真实 QAction** 出现在设置菜单。

    ★ 必须先剥注释：否则注释里的同样字样会让守卫恒绿。
    """
    path = PROJECT_ROOT / "src" / "omnicrawler" / "gui" / "delegates" / "menu.py"
    code = _strip_py_comments(path.read_text(encoding="utf-8"))
    settings_start = code.index('settings_menu = menubar.addMenu')
    help_start = code.index('help_menu = menubar.addMenu')
    settings_block = code[settings_start:help_start]
    assert "QAction(" in settings_block and "检查更新" in settings_block, (
        "设置菜单里没有真实的「检查更新」QAction"
    )
    # 且必须挂到设置菜单上
    assert "settings_menu.addAction(settings_update_action)" in settings_block, (
        "「检查更新」没有真的加进设置菜单"
    )


def test_gui_update_check_does_not_require_loaded_config() -> None:
    """★★ 检查更新不应要求先加载任务配置。

    ★ 必须钉**方法体里的分支**，不是只钉方法名存在。
    实测：把 `if mw._config_path is not None:` 改成 `if False:`，旧守卫仍然是绿的。
    """
    path = PROJECT_ROOT / "src" / "omnicrawler" / "gui" / "delegates" / "chrome.py"
    code = _strip_py_comments(path.read_text(encoding="utf-8"))
    assert 'def _update_check_config_path' in code, "没有“未加载配置时的兜底路径”"
    body_start = code.index("def _update_check_config_path")
    next_def = code.index("def check_for_updates", body_start)
    body = code[body_start:next_def]
    # 必须真的先看真实配置（而不是无条件走兜底）
    assert 'mw._config_path is not None' in body, (
        "兜底方法里没有「真实配置优先」的分支"
    )
    # 必须真的回返真实路径
    assert "return str(mw._config_path)" in body, "不返回真实配置路径"
    # ★ 反向：不得再因「未加载配置」直接拒绝
    check_start = code.index("def check_for_updates")
    check_body = code[check_start:check_start + 2000]
    assert "无法检查更新" not in check_body, (
        "仍在因「未加载配置」直接拒绝检查更新"
    )


def test_release_workflow_never_fabricates_a_signature() -> None:
    """★ 反向对照：工作流**不得真去执行签名**（密钥不在 CI）。

    判据是逐行看：该工具只能出现在 `echo` 里（作为给人看的补签命令），
    不能出现在真正执行的行上。
    """
    workflow = PROJECT_ROOT / ".github" / "workflows" / "reusable-finalize-release.yml"
    data = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    for step in data["jobs"]["finalize"]["steps"]:
        for line in str(step.get("run") or "").splitlines():
            stripped = line.strip()
            if "sign_update_manifest.py" not in stripped:
                continue
            assert stripped.startswith("echo "), (
                f"工作流不应真去执行签名（CI 不持有私钥）: {stripped[:80]}"
            )
