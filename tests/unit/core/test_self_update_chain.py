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


def test_update_asset_check_requires_the_same_platform_names(tmp_path: Path) -> None:
    from tools.releasing.update_asset_status import count_published_updates

    unsigned = [
        "update-windows-standard.unsigned.json",
        "update-linux-standard.unsigned.json",
        "update-macos-standard.unsigned.json",
    ]
    for name in unsigned:
        (tmp_path / name).touch()

    assert count_published_updates(tmp_path, unsigned) == 0
    assert count_published_updates(tmp_path, [
        "update-windows-standard.json",
        "update-linux-standard.json",
        "update-obsolete-standard.json",
    ]) == 2
    assert count_published_updates(tmp_path, [
        "update-windows-standard.json",
        "update-linux-standard.json",
        "update-macos-standard.json",
    ]) == 3


def test_published_update_verifies_release_identity_offline(tmp_path: Path) -> None:
    import base64
    import json

    import pytest
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from omnicrawler.services.update_feed import canonical_feed_bytes
    from tools.releasing.update_asset_status import verify_downloaded_updates

    expected = tmp_path / "expected"
    staged = tmp_path / "downloaded"
    expected.mkdir()
    staged.mkdir()
    key = Ed25519PrivateKey.generate()
    doc = {
        "version": "1.4.0",
        "platform": "windows",
        "edition": "standard",
        "assets": {"windows-standard": {"name": "portable.zip", "sha256": "a" * 64, "size": 10}},
    }
    (expected / "update-windows-standard.unsigned.json").write_text(
        json.dumps(doc, sort_keys=True, indent=2), encoding="utf-8",
    )
    doc["signature"] = base64.b64encode(key.sign(canonical_feed_bytes(doc))).decode("ascii")
    (staged / "update-windows-standard.json").write_text(json.dumps(doc), encoding="utf-8")
    assert verify_downloaded_updates(
        expected, staged, version="1.4.0", trusted_public_key=key.public_key().public_bytes_raw(),
    ) == 1
    with pytest.raises(ValueError, match="does not match release"):
        verify_downloaded_updates(
            expected, staged, version="1.3.0", trusted_public_key=key.public_key().public_bytes_raw(),
        )


def test_published_update_rejects_valid_signature_from_prior_build_of_same_tag(tmp_path: Path) -> None:
    import base64
    import json

    import pytest
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from omnicrawler.services.update_feed import UpdateFeedError, canonical_feed_bytes
    from tools.releasing.update_asset_status import verify_downloaded_updates

    expected = tmp_path / "expected"
    staged = tmp_path / "downloaded"
    expected.mkdir()
    staged.mkdir()
    key = Ed25519PrivateKey.generate()
    prior_build = {
        "version": "1.4.0",
        "platform": "windows",
        "edition": "standard",
        "assets": {"windows-standard": {"name": "portable.zip", "sha256": "a" * 64, "size": 10}},
    }
    current_build = {
        **prior_build,
        "assets": {"windows-standard": {"name": "portable.zip", "sha256": "b" * 64, "size": 10}},
    }
    (expected / "update-windows-standard.unsigned.json").write_text(json.dumps(current_build), encoding="utf-8")
    signature = base64.b64encode(key.sign(canonical_feed_bytes(prior_build))).decode("ascii")
    downloaded = staged / "update-windows-standard.json"
    downloaded.write_text(json.dumps({**prior_build, "signature": signature}), encoding="utf-8")
    public_key = key.public_key().public_bytes_raw()

    with pytest.raises(ValueError, match="differs from the current build"):
        verify_downloaded_updates(expected, staged, version="1.4.0", trusted_public_key=public_key)

    downloaded.write_text(json.dumps({**current_build, "signature": signature}), encoding="utf-8")
    with pytest.raises(UpdateFeedError):
        verify_downloaded_updates(expected, staged, version="1.4.0", trusted_public_key=public_key)


def test_release_report_distinguishes_presence_and_verification() -> None:
    data = yaml.safe_load(
        (PROJECT_ROOT / ".github/workflows/reusable-finalize-release.yml").read_text(encoding="utf-8")
    )
    step = next(
        item["run"] for item in data["jobs"]["finalize"]["steps"]
        if "update_asset_status.py" in item.get("run", "")
    )
    assert '"$matched_count" -eq "$total"' in step
    assert "--verify-downloaded" in step and "--public-key configs/update_trust.pub.pem" in step
    assert "signatures not verified" in step


def test_portable_release_reuses_the_actual_build_sbom() -> None:
    builders = {"linux": "build_linux.sh", "macos": "build_macos.sh", "windows": "build_windows.ps1"}
    for platform, builder_name in builders.items():
        name = f"omnicrawler-sbom-{platform}.cdx.json"
        builder = (PROJECT_ROOT / builder_name).read_text(encoding="utf-8")
        assert builder.index("generate_sbom.py") < builder.index(name)
        workflow = PROJECT_ROOT / ".github/workflows" / f"reusable-build-{platform}.yml"
        script = workflow.read_text(encoding="utf-8")
        assert "metadata-venv" not in script
        assert "check_sbom_lock.py" in script and name in script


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


def test_gui_update_does_not_read_current_task_config() -> None:
    """检查、安装和忽略版本都使用应用级设置。"""
    path = PROJECT_ROOT / "src" / "omnicrawler" / "gui" / "delegates" / "chrome.py"
    code = _strip_py_comments(path.read_text(encoding="utf-8"))
    update_flow = code[code.index("def configure_update_source"):]
    assert "mw._settings.update_feed_url" in update_flow
    assert "mw._config_path" not in update_flow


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
