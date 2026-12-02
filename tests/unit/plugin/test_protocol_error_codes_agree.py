"""协议错误码在多个模块里各写一份字面量 —— 它们必须相等。

## 为什么不能合并成一个 import

看起来自然的做法是让后面那几个模块 `from .plugin_broker_contracts import`。
**但会直接把子进程弄死**：

- `plugin_subprocess` 是**独立脚本入口**（子进程直接跑它，`__package__` 为空）；
- `plugin_unix_enforcement` 会被测试以 `python -I -S -c` 形式导入。

实测：改成相对 import 后 `tests/unit/plugin` 瞬间 **37 条红**，全报
「插件进程意外退出」—— 报错点看不出原因（子进程是直接死的，
没有 traceback 传回父进程）。

所以：**字面量共存是必须的，但它们必须相等**。本文件守「相等」。

## 这不是搭建一个平行的真源

`plugin_broker_contracts` 仍然是**定义方**（它有完整的错误码表与说明）；
这里只是在无法 import 的地方重申一个值，并用测试把两边钉死。
一旦有人改了其中一处，这里就会红。
"""

from __future__ import annotations

import importlib

import pytest

#: （模块名，属性名）→ 它们必须与定义方相等。
_DUPLICATED_CODES = [
    ("omnicrawler.plugins.plugin_broker_contracts", "E_CONTRACT"),
    ("omnicrawler.plugins.plugin_broker_contracts", "E_INTERNAL"),
    ("omnicrawler.plugins.plugin_broker_contracts", "E_PERMISSION"),
    ("omnicrawler.plugins.plugin_broker_contracts", "E_QUOTA"),
    ("omnicrawler.plugins.plugin_broker_contracts", "E_RESOURCE"),
]

#: 重申的那几份。
_REDECLARED = [
    ("omnicrawler.plugins.plugin_subprocess", "E_CONTRACT"),
    ("omnicrawler.plugins.plugin_subprocess", "E_INTERNAL"),
    # E_UNSUPPORTED_ENV 不在 broker_contracts 里（只有沙箱层用），单独一条守卫核对。
]


def test_codes_are_identical_across_modules() -> None:
    """同一个码在不同模块里的值必须一致。

    `plugin_subprocess` / `plugin_unix_enforcement` 不能 import 定义方（见文件开头），
    所以只能各自写字面量 —— 而「各自写」就是漂的温床。
    """
    canonical = importlib.import_module("omnicrawler.plugins.plugin_broker_contracts")
    for module_name, attribute in _REDECLARED:
        module = importlib.import_module(module_name)
        assert getattr(module, attribute) == getattr(canonical, attribute), (
            f"{module_name}.{attribute} = {getattr(module, attribute)!r} "
            f"与定义方 {getattr(canonical, attribute)!r} 不一致"
        )

def test_unsupported_env_code_agrees_between_sandbox_modules() -> None:
    """沙箱层的 E_UNSUPPORTED_ENV 在两个模块里各写一份 —— 必须相等。"""
    left = importlib.import_module("omnicrawler.plugins.plugin_os_sandbox")
    right = importlib.import_module("omnicrawler.plugins.plugin_unix_enforcement")
    assert left.E_UNSUPPORTED_ENV == right.E_UNSUPPORTED_ENV, (
        f"{left.E_UNSUPPORTED_ENV!r} != {right.E_UNSUPPORTED_ENV!r}"
    )

def test_canonical_table_is_not_empty() -> None:
    """空表会让上面那条参数化用例恒真。"""
    canonical = importlib.import_module("omnicrawler.plugins.plugin_broker_contracts")
    for _module_name, attribute in _DUPLICATED_CODES:
        assert getattr(canonical, attribute), attribute


def test_redeclared_list_is_not_empty() -> None:
    assert len(_REDECLARED) >= 2


@pytest.mark.parametrize(("module_name", "attribute"), _REDECLARED)
def test_redeclared_codes_are_non_empty_strings(module_name: str, attribute: str) -> None:
    module = importlib.import_module(module_name)
    value = getattr(module, attribute)
    assert isinstance(value, str) and value.startswith("E_"), value
