"""帮助文案里的「默认值」必须与真实配置默认值一致。

## 为什么要有这个文件

`help_registry` 的每条文案都有一段 `default_behavior`，
界面上会直接展示给用户。而真正的默认值在
`core/config_defaults.py`。两个地方各写一份，就必然漂 —— 而且漂的方向
特别坏：用户看到的是文案，跑出来的是代码。

实测（2026-12-01 那次收敛）：

    concurrency   field_spec「2（均衡模式）」   help_registry「默认 4」   代码 4
    timeout       field_spec「30 秒」          help_registry「默认 25」   代码 25

那次把文案收敛到了 `help_registry`，但**没有一条守卫去核对
「文案里写的默认值 == `DEFAULTS` 里的真实值」**。本文件把它变成可执行判据。

它不直接去读文案里的数字（那会变成又一份手抄），而是：
对每条**声明了默认值**的条目，验证它提到的数字与 `DEFAULTS` 一致。
"""

from __future__ import annotations

import re

import pytest

from omnicrawler.core.config_defaults import DEFAULTS
from omnicrawler.services.help_registry import HELP_ENTRIES

#: help_id -> （DEFAULTS 里的真实值，在文案里应当出现的形式）
#:
#: 只列**文案里明确写了默认值**的条目；不写默认值的条目不强求。
_DECLARED_DEFAULTS = {
    "crawl.concurrency": ("crawl", "concurrency"),
    "crawl.max_pages": ("crawl", "max_pages"),
    "crawl.max_depth": ("crawl", "max_depth"),
    "http.delay": ("http", "delay_seconds"),
    "http.timeout": ("http", "timeout_seconds"),
}


def _real_value(section: str, key: str):
    return DEFAULTS[section][key]


@pytest.mark.parametrize("help_id", sorted(_DECLARED_DEFAULTS))
def test_declared_default_matches_real_config(help_id: str) -> None:
    """文案里声称的默认值必须等于真实配置默认值。"""
    section, key = _DECLARED_DEFAULTS[help_id]
    real = _real_value(section, key)
    entry = HELP_ENTRIES[help_id]
    text = f"{entry.default_behavior} {entry.how}"

    if isinstance(real, bool):
        pytest.skip("布尔型默认值在文案里是「开启/关闭」措辞，不做数字比对")

    # 文案里出现的第一个数字就是它声称的默认值（例：「默认 25 秒」）。
    match = re.search(r"\d+(?:\.\d+)?", text)
    assert match, f"{help_id} 声称了默认值但文案里没有数字：{text!r}"
    claimed = float(match.group(0))
    assert claimed == float(real), (
        f"{help_id}: 文案说\u300c{text}\u300d，而 DEFAULTS[{section}][{key}] = {real!r}"
    )


def test_every_help_entry_has_a_default_behavior_sentence() -> None:
    """八段式文案的「默认行为」不能为空——界面会直接展示它。"""
    empty = [help_id for help_id, entry in HELP_ENTRIES.items() if not entry.default_behavior.strip()]
    assert not empty, f"这些条目缺默认行为：{empty}"


def test_declared_defaults_table_is_not_empty() -> None:
    """空表会让上面所有参数化用例恒真。"""
    assert len(_DECLARED_DEFAULTS) >= 5
