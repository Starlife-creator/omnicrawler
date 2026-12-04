"""工作区临时产物清理工具的安全判据。

## 这个工具为什么必须存在

``DIRECTORIES.md` 从 2026-11-29 起写着根目录 ``tools/`` 的职责包括
「**临时产物清理**」，但那里只有 ``check_workspace_map.py` —— 一个承诺了、
却不存在的工具。根目录实测有 475 MB 可回收产物（`.audit-tmp` 345 MB、
`.tmp` 130 MB），全靠人记哪个能删。

## 判据（为什么每一条都必要）

| 场景 | 期望 | 为什么 |
|---|---|---|
| ``keep|no`` 条目 | **绝不删** | `.recover-tmp` 是对象库事故唯一的恢复手段 |
| ``repo|no`` 条目 | **绝不删** | 两个 git 仓库 |
| ``foreign|n/a`` 条目 | **绝不删** | `.workbuddy` 不是本项目的东西 |
| 清单里误标 ``keep|yes`` | **仍不删** | 类别优先于可删列（两列冲突取保守方）|
| 清单缺失 | **判红**，不回退成「全删」 | 读不到清单就不知道什么能删 |
| 清单为空 | **判红** | 空集合会让所有断言恒真 |
| 默认 | **dry-run**，不删任何东西 | 误删 475 MB 的真源是不可恢复的 |
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[4]  # 工作区根（tests → unit → tools → tests → OmniCrawler → 根）
_TOOL = _ROOT / "tools" / "workspace_clean.py"

#: 工作区根**不在任何 git 仓库里**，CI 克隆出来的树里根本没有它。
#: 与仓内其他依赖兄弟仓的用例同一处理（如 test_component_recipe_raw.py）：
#: 路径不存在就 skip，而不是把一个**本机工作区才有**的前提变成 CI 的红。
pytestmark = pytest.mark.skipif(
    not _TOOL.is_file(),
    reason="需要工作区根的 tools/workspace_clean.py（不在任何 git 仓库里）",
)


def _load():
    """按路径加载根目录工具（它不在任何 Python 包里）。"""
    assert _TOOL.is_file(), f"缺工具 {_TOOL}"
    spec = importlib.util.spec_from_file_location("workspace_clean", _TOOL)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _workspace(tmp_path: Path, manifest: str) -> Path:
    (tmp_path / "DIRECTORIES.ignore").write_text(manifest, encoding="utf-8")
    return tmp_path


def test_dry_run_deletes_nothing(tmp_path: Path) -> None:
    """★ 默认必须什么都不删 —— 误删真源不可恢复。"""
    module = _load()
    root = _workspace(tmp_path, ".tmp|temp|yes|临时\n")
    (root / ".tmp").mkdir()
    (root / ".tmp" / "a.bin").write_bytes(b"x" * 10)

    assert module.main(["--root", str(root)]) == 0
    assert (root / ".tmp" / "a.bin").exists(), "dry-run 竟然删了东西"


def test_apply_removes_only_temp_yes(tmp_path: Path) -> None:
    module = _load()
    root = _workspace(
        tmp_path,
        ".tmp|temp|yes|临时\n"
        ".recover-tmp|keep|no|抢救备份\n"
        "OmniCrawler|repo|no|主仓\n"
        ".workbuddy|foreign|n/a|别人的\n"
        "memory|keep|no|工作记忆\n",
    )
    for name in (".tmp", ".recover-tmp", "OmniCrawler", ".workbuddy", "memory"):
        (root / name).mkdir()
        (root / name / "keep.txt").write_text("x", encoding="utf-8")

    assert module.main(["--root", str(root), "--apply"]) == 0

    assert not (root / ".tmp").exists(), "temp|yes 应该被删"
    for protected in (".recover-tmp", "OmniCrawler", ".workbuddy", "memory"):
        assert (root / protected).exists(), f"{protected} 不能删（类别是不保守的）"


def test_keep_category_wins_over_yes_flag(tmp_path: Path) -> None:
    """★ 双保险：清单若误把 keep 标成 yes，仍然不删（冲突取保守方）。"""
    module = _load()
    root = _workspace(tmp_path, "precious|keep|yes|清单写错了\n")
    (root / "precious").mkdir()
    (root / "precious" / "data.txt").write_text("irreplaceable", encoding="utf-8")

    assert module.main(["--root", str(root), "--apply"]) == 0
    assert (root / "precious" / "data.txt").exists(), "keep 类别必须压过 yes 标记"


def test_missing_manifest_fails(tmp_path: Path) -> None:
    """读不到清单 ⇒ 判红，不能回退成「全删」。"""
    module = _load()
    assert module.main(["--root", str(tmp_path)]) != 0


def test_empty_manifest_fails(tmp_path: Path) -> None:
    """★ 空集合不是通过（只有注释的清单等于没有清单）。"""
    module = _load()
    root = _workspace(tmp_path, "# 只有注释\n\n")
    assert module.main(["--root", str(root)]) != 0


def test_only_filter_is_honoured(tmp_path: Path) -> None:
    module = _load()
    root = _workspace(tmp_path, ".tmp|temp|yes|a\n.scratch|temp|yes|b\n")
    for name in (".tmp", ".scratch"):
        (root / name).mkdir()

    assert module.main(["--root", str(root), "--apply", "--only", ".tmp"]) == 0
    assert not (root / ".tmp").exists()
    assert (root / ".scratch").exists(), "--only 之外的不该被动"


def test_real_manifest_protects_recover_tmp() -> None:
    """用**真实**清单跑一次 plan：`.recover-tmp` 绝不出现在待删列表里。"""
    module = _load()
    targets, problems = module.plan(_ROOT)
    assert not problems, problems
    names = {entry.name for entry, _path, _size in targets}
    assert ".recover-tmp" not in names
    assert "OmniCrawler" not in names
    assert "memory" not in names
    assert "user-test-runs" not in names


def test_acl_protected_dir_is_skipped_not_failed(tmp_path: Path, monkeypatch) -> None:
    """★★ 受 ACL 保护的目录归入 `[SKIP]`，**不判红**。

    实测（2026-12-04）：工作区根上有 `Everyone:(CI)(DENY)(DC)`，于是部分**历史**目录
    `rmtree` 得 `PermissionError` —— 而新建的同名目录却删得掉。

    ★ 那是**环境边界**，不是工具故障。报 `[FAIL]` 会让人以为工具坏了，
    于是去 `takeown` / 提权 —— 为了删 0 字节空壳而扩大权限，风险远大于收益。
    """
    module = _load()
    root = _workspace(tmp_path, ".tmp|temp|yes|临时")
    (root / ".tmp").mkdir()
    (root / ".tmp" / "a.bin").write_bytes(b"x")

    def refuse(_path):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(module, "_remove", refuse)
    code = module.main(["--root", str(root), "--apply"])

    assert code == 0, "ACL 保护不应被判成失败"
    assert (root / ".tmp").exists(), "被测对象不该真的被删"


def test_file_permission_error_still_fails(tmp_path: Path, monkeypatch) -> None:
    """★ 反向对照：**文件**上的 PermissionError 仍必须判红。

    上一条把「目录 + PermissionError」归为 skip。若不加区分，
    真正的权限问题会被一并吃掉 —— 那就把守卫变成了遮羞布。
    """
    module = _load()
    root = _workspace(tmp_path, ".tmp|temp|yes|临时")
    target = root / ".tmp"
    target.write_bytes(b"x")  # 文件，不是目录

    def refuse(_path):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(module, "_remove", refuse)
    code = module.main(["--root", str(root), "--apply"])
    assert code != 0, "文件上的权限错误必须判红"
