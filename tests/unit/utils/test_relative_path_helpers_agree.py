"""五份「安全相对路径」实现必须对**同一类危险输入**给出同一结论。

## 为什么要有这个文件

同一形状的校验在本仓有五份：

| 模块 | 用途 |
|---|---|
| `core/archive_security._safe_relative` | 签名包 / 升级包 ZIP 成员 |
| `fetching/archives._safe_relative_path` | 已废弃的过渡实现 |
| `plugins/package_manifest._safe_relative_path` | 插件/模板/组件包清单 |
| `services/component_recipe._safe_relative` | 组件 recipe 的构件落盘路径 |
| `services/component_manager._safe_component_path` | 已安装组件包内成员 |

它们的**错误类型与消息不同是合理的**（各自属于不同的失败域），但**判据不能不同**：
少一条规则的那一份就是一个洞。本轮实测：`plugins/package_manifest._safe_relative_path`
缺了「盘符」这一条，于是 `C:/Users/x/.ssh/id_ed25519` 能通过校验并被复制进安装目录
—— 其余四份都拦得住。

本文件不改这些实现的内部结构（那会是一轮高风险重构），只把「它们必须一致」
变成可执行的断言：以后谁再新增一份，或改动其中一份而漏了另一份，这里会红。
"""

from __future__ import annotations

import pytest

from omnicrawler.core.archive_security import _safe_relative as archive_security_safe
from omnicrawler.fetching.archives import _safe_relative_path as deprecated_archives_safe
from omnicrawler.plugins.package_manifest import _safe_relative_path as manifest_safe
from omnicrawler.services.component_manager import _safe_component_path as component_member_safe
from omnicrawler.services.component_recipe import _safe_relative as recipe_safe

HELPERS = {
    "core.archive_security": archive_security_safe,
    "fetching.archives(deprecated)": deprecated_archives_safe,
    "plugins.package_manifest": manifest_safe,
    "services.component_recipe": recipe_safe,
    "services.component_manager": component_member_safe,
}

#: 每一份实现都**必须拒绝**的输入 —— 任何一份放行就是可被利用的缺口。
MUST_REJECT = (
    "",              # 空
    ".",             # 当前目录 —— PurePosixPath(".").parts == ()，索引 parts[0] 前必须先判空
    "..",            # 就是上一级
    "a/../b",        # 穿越
    "/etc/passwd",   # 绝对路径（POSIX）
    "C:evil.txt",    # 盘符相对（Windows）
    "C:/evil.txt",   # 盘符 + 斜杠（Windows）
    "c:../x",        # 盘符 + 穿越
    # ★ 2026-12-02：**非首段的**冒号段。PurePosixPath 看不出危险，但落到
    #   Windows 的 Path(*parts) 时 "b:" 会被当成盘符 —— 实测
    #   (dest / Path("a/b:c")).resolve() == Path("b:c")，已逃出 dest。
    "a/b:c",
    "a/b:c/d",
)


@pytest.mark.parametrize("helper_name", sorted(HELPERS))
@pytest.mark.parametrize("value", MUST_REJECT)
def test_every_helper_rejects_dangerous_paths(helper_name: str, value: str) -> None:
    helper = HELPERS[helper_name]
    with pytest.raises(Exception) as caught:
        helper(value)
    # 断言「是受控的路径拒绝」，不是被别的意外（IndexError / AttributeError）碰到。
    assert isinstance(caught.value, (ValueError,)) and not isinstance(
        caught.value, (IndexError, AttributeError, TypeError)
    ), f"{helper_name} 对 {value!r} 抛的是 {type(caught.value).__name__}：{caught.value}"


@pytest.mark.parametrize("helper_name", sorted(HELPERS))
@pytest.mark.parametrize("value", ("ok.txt", "lib/util.py", "a/b/c.tar.gz"))
def test_every_helper_accepts_ordinary_payload_paths(helper_name: str, value: str) -> None:
    """反向对照：正常载荷路径必须全部放行，否则所有包都装不上。"""
    assert HELPERS[helper_name](value) is not None
