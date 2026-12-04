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
import os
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


def test_reclaimed_bytes_exclude_skipped_entries(tmp_path: Path, monkeypatch, capsys) -> None:
    """★★ 报出来的回收量必须是**真删掉的**字节，不能把跳过的也算进去。

    实测（2026-12-04）：原实现打印 `_human(total)` —— `total` 是**所有待删条目**的
    大小之和，被 ACL 跳过、仍留在盘上的目录也在里面。于是

        [OK] 已清理 N 项，回收 568 MB

    而实际一个字节都没少。用户下一次清理时会照着这个数字估可用空间。
    """
    module = _load()
    root = _workspace(tmp_path, ".tmp|temp|yes|a\n.stuck|temp|yes|b\n")
    (root / ".tmp").mkdir()
    (root / ".tmp" / "a.bin").write_bytes(b"x" * 1000)
    (root / ".stuck").mkdir()
    (root / ".stuck" / "b.bin").write_bytes(b"x" * 5000)

    original_remove = module._remove

    def half_refuse(path: Path) -> None:
        if path.name == ".stuck":
            raise PermissionError(13, "Access is denied")
        original_remove(path)

    monkeypatch.setattr(module, "_remove", half_refuse)
    assert module.main(["--root", str(root), "--apply"]) == 0

    out = capsys.readouterr().out
    assert not (root / ".tmp").exists()
    assert (root / ".stuck").exists()
    summary = [line for line in out.splitlines() if "已清理" in line]
    assert summary, out
    # ★ 判据放在**汇总行**上：不得出现 KB 量级（真删的只有 1000 B）。
    #   第一版写的是「不得出现 6.0 KB」—— 而 6000 B 会被 `_human` 格式化成
    #   **5.9 KB**，于是装回缺口后照样绿（反向断言当场抓到）。守卫要按**量级**判，
    #   不要猜格式化后的具体数字。
    assert "KB" not in summary[0], summary[0]
    assert "1000 B" in summary[0], summary[0]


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


def test_unreadable_dir_reports_unknown_size_not_zero(tmp_path: Path, monkeypatch) -> None:
    r"""★★ **读不到的目录不能报 0 B** —— 那会让人以为它是空的。

    实测教训（2026-12-04）：用户在普通 PowerShell 里看到 `.tmp\pytest-of-Lenovo`
    有 **3032 个文件**，而本工具报 **0 B** —— 因为 `_size_of` 在 `OSError` 时返 0。

    ★ 本机沙箱读不了那些目录，于是「测不了」被当成了「是空的」。
    这两件事不能合并成一个 0。现返 `None` → 展示为「大小未知」。
    """
    module = _load()
    root = _workspace(tmp_path, ".tmp|temp|yes|临时")
    (root / ".tmp").mkdir()
    (root / ".tmp" / "a.bin").write_bytes(b"x")

    original = module._size_of

    def unreadable(path):
        # 模拟「目录不可读」：返 None。不要挡住真实路径上的正常计算。
        return None if path.name == ".tmp" else original(path)

    monkeypatch.setattr(module, "_size_of", unreadable)
    targets, problems = module.plan(root)

    assert not problems
    assert len(targets) == 1
    _entry, _path, size = targets[0]
    assert size == -1, f"读不到的目录应标记为 -1（未知），实得 {size}"


def test_size_of_uses_os_walk_so_unreadable_dirs_are_detected(tmp_path: Path, monkeypatch) -> None:
    """★★ `_size_of` 必须用 `os.walk(onerror=...)`，**不能用 `Path.rglob`**。

    实测（2026-12-04）：`Path.rglob` 对**不可读子目录是静默跳过**的，
    不抛 `PermissionError` ⇒ 任你 `except` 写得再对也永远不会触发。

    所以守卫要钉的是「**用㄂个遍历原语**」，不是「有没有 except」。
    """
    module = _load()
    target = tmp_path / "mixed"
    target.mkdir()
    (target / "ok.bin").write_bytes(b"12345")
    blocked = target / "blocked"
    blocked.mkdir()
    (blocked / "hidden.bin").write_bytes(b"x" * 999)

    # 模拟真实 `os.walk` 形态：先 yield 一层能看见的，再因不可读目录调 onerror。
    def fake_walk(top, onerror=None, followlinks=False):
        yield (str(top), ["blocked"], ["ok.bin"])
        if onerror is not None:
            onerror(PermissionError(13, "Access is denied"))

    # ★ 只替换**本工具的遍历入口**（`module._WALK`），不要替换全局 `os.walk`：
    #   `shutil.rmtree` 内部也调 `os.walk(topdown=...)`，换掉全局会让本轮测试的
    #> teardown（`remove_work_dir`）拿到这个不认 `topdown` 的假实现，
    #> 于是全量套件报 1 个 `TypeError: got an unexpected keyword argument 'topdown'`
    #> 的「ERROR at teardown」—— 与被测对象毫无关系（2026-12-04 实测）。
    original_walk = os.walk
    monkeypatch.setattr(module, "_WALK", fake_walk)

    # ★ 反向对照：标准库的 `os.walk` 必须**原样未动**。守卫被写成
    #   `monkeypatch.setattr(module.os, "walk", ...)` 时，`shutil.rmtree`（测试收尾
    #   删 `work/`）会拿到这个不认 `topdown` 的假实现 ⇒ 全量套件报
    #   「ERROR at teardown」。这条断言让「污染进程级标准库」当场变红。
    assert os.walk is original_walk, "测试不得替换全局 os.walk（会污染 shutil.rmtree）"

    assert module._size_of(target) is None, (
        "子目录读不到时必须返 None（未知），不能只算能看见的那一部分"
    )

