"""插件/模板/组件包的清单路径不得指向**包目录之外**。

## 为什么要有这个文件

package_manifest.verify_package 用清单里的 files 键去算每个文件的 sha256，
package_importer.import_package_folder 再用同一批键去 shutil.copyfile。
两处都做 package_dir / Path(*parts)。

旧实现在 _safe_relative_path 里只拦了：空值、反斜杠、绝对路径、".."、"."。
**Windows 盘符相对路径不在其中**（实测）：

    "C:evil.txt"   -> parts=("C:evil.txt",)    -> Path("pkgdir") / "C:evil.txt" = "C:\\evil.txt"
    "C:/evil.txt"  -> parts=("C:", "evil.txt") -> 同上
    "c:../x"       -> parts=("c:..", "x")      -> "C:\\x"

也就是说：一份签名合法、哈希自洽的恶意包，可以在清单里写
"C:/Users/<someone>/.ssh/id_ed25519": "sha256:..."，让验签读它、
让安装把它复制进安装目录 —— **读的是包目录之外的任意同盘文件**。
签名保护的是「作者声明了什么」，不保护「声明指向哪里」。

同一判据在 core/archive_security._safe_relative 与
services/component_recipe._safe_relative 里**早就有了**（":" in path.parts[0]），
只有包清单这一份漏了 —— 典型的「同一形状三份实现，改了两份」。
"""

from __future__ import annotations

import pytest

from omnicrawler.plugins.package_manifest import PackageManifestError, _safe_relative_path

#: 盘符形态：裸盘符相对、带斜杠、带 ".."、大小写混写。
DRIVE_RELATIVE = (
    "C:evil.txt",
    "C:/evil.txt",
    "c:../x",
    "Z:\\\\x",
    # ★ 非首段的冒号段：PurePosixPath 无害，但 Windows 的 Path(*parts) 会把
    #   "b:" 当盘符（实测 (dest / Path("a/b:c")).resolve() == Path("b:c")）。
    "a/b:c",
    "a/b:c/d",
)

#: 旧的几道拦截必须保持（不要为了修一处而放松另一处）。
STILL_REJECTED = (
    "",
    "/etc/passwd",
    "..\\\\x",
    "a/../../b",
    "a\\\\b",
)


@pytest.mark.parametrize("value", DRIVE_RELATIVE)
def test_drive_relative_paths_are_rejected(value: str) -> None:
    with pytest.raises(PackageManifestError):
        _safe_relative_path(value)


@pytest.mark.parametrize("value", STILL_REJECTED)
def test_pre_existing_rejections_are_kept(value: str) -> None:
    with pytest.raises(PackageManifestError):
        _safe_relative_path(value)


def test_single_dot_segments_are_normalized_away_not_a_hole() -> None:
    """`a/./b` 被 PurePosixPath 归一成 `a/b` —— 落到包内，不是穿越。

    这是本文件唯一一条**刻意不拦**的形态：`"." in path.parts` 在 PurePosixPath 上
    永远为假（"." 段已被归一化），所以那半个条件实际是死代码。记录在此，
    免得下次有人把它当缺口重新"修"一遍。
    """
    assert _safe_relative_path("a/./b").parts == ("a", "b")


def test_normal_payload_paths_are_accepted() -> None:
    """反向对照：正常载荷路径不能被误拦（否则所有包都装不上）。"""
    assert _safe_relative_path("plugin.py").parts == ("plugin.py",)
    assert _safe_relative_path("lib/util.py").parts == ("lib", "util.py")
    assert _safe_relative_path("assets/a-b_c.1.json").name == "a-b_c.1.json"
