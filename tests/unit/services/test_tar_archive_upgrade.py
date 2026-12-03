r"""Linux 便携包（`.tar.xz`）的全量落地路径（实测缺陷后修复）。

## 缺陷

`services/updater.apply_archive()` 此前**无条件** `zipfile.ZipFile(...)`，
而 Linux 的主产物是 `.tar.xz`（`build_linux.sh` 只产它、不产 zip）。

实测：

    apply_archive(pkg.tar.xz, ...) -> BadZipFile: File is not a zip file

后果：Linux 用户一旦走到「全量兜底」（跨大版本，或本版没产变更包）
就失败。而 v1.2.6 恰好没有变更包 ⇒「1.2.6 → 1.2.7」在 Linux 上**必然踩到**。

## 旧测试为何没发现（假绿）

`tests/unit/cli/test_self_update.py` 用 `_write_portable_zip()` 造了一个
**名字叫 `.tar.xz`、内容却是 zip** 的文件：

    pkg = _write_portable_zip(
        feed_dir / "OmniCrawler-99.0.0-Linux-Portable-Standard.tar.xz",  # 名字是 tar.xz
        files={...},                                                      # 内容却是 zip
    )

**测试的名字骗过了测试本身。**

## 修法

1. `core/archive_security.py` 新增 tar 适配器：`validate_tar_archive` /
   `copy_tar_member` / `open_tar_archive`。判据与 zip 侧**逐条同源**
   （路径安全、体积上限、重复路径、符号链接/硬链接/设备文件拒绝、
   原子改名、权限位往返），只差“怎么从容器里取字节”。
2. `services/updater.apply_archive()` 按扩展名分派；新增 `_apply_tar_archive()`，
   与 zip 分支同样“先核整包哈希、不符则一个文件都不写”、同样保留用户所有区域、
   同样改名让位与回滚。

★ 同时删掉一条我自己写出来的**死判据**：
`if copy_tar_member(...) is None` —— 该函数恒返回 `str`，失败一律抛异常，
所以那个分支**永不可能触发**。写成死判据比不写更糟：它让人以为已经守住了。

## 守卫（均含反向断言）

- 真实 `.tar.xz` 整包能落地（用 `tarfile` 真写一个，**不再用 zip 假装**）；
- ★ 反向：同一份内容若**声称**的 sha256 不对 ⇒ 必须拒绝且一个文件都不写；
- ★ 反向：tar 里带符号链接 ⇒ 必须拒绝；
- ★ 反向：`configs/` 在 tar 里出现 且本机已有 ⇒ 必须保留本地那份。
"""

from __future__ import annotations

import hashlib
import io
import tarfile
from pathlib import Path

import pytest

from omnicrawler.services.updater import UpgradeManager


def _tar_xz(path: Path, files: dict[str, bytes], *, symlink: str | None = None) -> Path:
    """造一个**真实的** `.tar.xz`（顶层目录 `OmniCrawler/`，与便携包一致）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:xz") as archive:
        for name, body in files.items():
            info = tarfile.TarInfo(f"OmniCrawler/{name}")
            info.size = len(body)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(body))
        if symlink:
            info = tarfile.TarInfo(f"OmniCrawler/{symlink}")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            archive.addfile(info)
    return path


def test_tar_xz_full_archive_lands(tmp_path: Path) -> None:
    """★★ Linux 主产物（.tar.xz）必须能全量落地。

    修前实测：`BadZipFile: File is not a zip file`。
    """
    app = tmp_path / "app"
    app.mkdir()
    (app / "old.txt").write_bytes(b"OLD")
    package = _tar_xz(tmp_path / "pkg.tar.xz", {"new.txt": b"NEW", "sub/deep.txt": b"DEEP"})
    digest = hashlib.sha256(package.read_bytes()).hexdigest()

    result = UpgradeManager(app).apply_archive(
        package, strip_root="OmniCrawler", expected_sha256=digest
    )

    assert (app / "new.txt").read_bytes() == b"NEW"
    assert (app / "sub" / "deep.txt").read_bytes() == b"DEEP"
    assert result["applied"] == 2


def test_tar_xz_rejects_wrong_hash_and_writes_nothing(tmp_path: Path) -> None:
    """★ 反向对照：整包哈希不对 ⇒ 拒绝，且**一个文件都不写**。"""
    app = tmp_path / "app"
    app.mkdir()
    package = _tar_xz(tmp_path / "pkg.tar.xz", {"new.txt": b"NEW"})
    bogus = "0" * 64

    with pytest.raises(ValueError, match="sha256"):
        UpgradeManager(app).apply_archive(
            package, strip_root="OmniCrawler", expected_sha256=bogus
        )

    assert not (app / "new.txt").exists(), "哈希不对时不得写入任何文件"


def test_tar_xz_rejects_symlink_members(tmp_path: Path) -> None:
    """★ 反向对照：tar 里的符号链接必须拒绝（zip 侧同样拒绝）。"""
    app = tmp_path / "app"
    app.mkdir()
    package = _tar_xz(tmp_path / "pkg.tar.xz", {"ok.txt": b"OK"}, symlink="evil")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()

    with pytest.raises(ValueError, match="link"):
        UpgradeManager(app).apply_archive(
            package, strip_root="OmniCrawler", expected_sha256=digest
        )


def test_tar_xz_preserves_user_owned_paths(tmp_path: Path) -> None:
    """★ 反向对照：tar 里带 `configs/` 且本机已有 ⇒ 保留本地那份。"""
    app = tmp_path / "app"
    (app / "configs").mkdir(parents=True)
    (app / "configs" / "project.yaml").write_bytes(b"USER-EDITED")
    package = _tar_xz(
        tmp_path / "pkg.tar.xz",
        {"configs/project.yaml": b"SHIPPED", "runtime/app.bin": b"NEW"},
    )
    digest = hashlib.sha256(package.read_bytes()).hexdigest()

    result = UpgradeManager(app).apply_archive(
        package, strip_root="OmniCrawler", expected_sha256=digest
    )

    assert (app / "configs" / "project.yaml").read_bytes() == b"USER-EDITED", (
        "用户配置被冲掉"
    )
    assert (app / "runtime" / "app.bin").read_bytes() == b"NEW"
    assert result["preserved"] == ["configs/project.yaml"]
