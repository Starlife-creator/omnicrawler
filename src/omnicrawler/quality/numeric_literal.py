"""十进制字面量判据 —— 叶子模块（不 import 同包任何东西）。

## 为什么单独成模块

``quality.quality`` 与 ``quality.table_fidelity`` 都要「这个值是不是有限十进制数」
这一个判据。若后者直接 ``from .quality import _numeric_value``，两个模块就构成
**import 环**（`check_architecture` 的环预算是单调门禁：8 > 7 立刻判红）。

三种走法里选了这一种：

* 让 `table_fidelity` 复制一份正则 —— 造第二份真源，两边漂移时无人发现；
* 让 `quality` 反向依赖 `table_fidelity` —— 环换个方向，预算照样超；
* 把判据下沉到叶子模块，两边都依赖它 —— **无环，且仍是一份真源**。

`normalizers.parse_money` 的延迟导入也留在这里（`money=True` 分支），
调用方零行为变化。
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

#: 有限十进制字面量：可选符号、可选千分位逗号、可选小数、可选科学计数法。
#: **刻意不接受**单位、空白分隔、百分号、日期 —— 那些要么有歧义、要么是另一种类型。
_DECIMAL_PATTERN = (
    r"[+-]?(?:(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
)

#: 单值长度上限（防御病态长串）。
_MAX_NUMERIC_LENGTH = 4096


def numeric_value(value: Any, *, money: bool = False) -> Decimal:
    """读一个有限十进制数 —— 不删单位、不删任意字符。

    Args:
        value: 待判定的值（``bool`` 一律拒绝：``True`` 不是数字）。
        money: 为 True 时，非纯十进制会先试一次 ``normalizers.parse_money``
            （剥离货币符号与千分位、中文数量级）。

    Raises:
        ValueError: 不是有限十进制数（附原因）。
    """
    if isinstance(value, bool):
        raise ValueError("boolean is not a number")
    text = str(value).strip()
    if len(text) > _MAX_NUMERIC_LENGTH:
        raise ValueError("numeric value is too long")
    if not re.fullmatch(_DECIMAL_PATTERN, text):
        if not money:
            raise ValueError("not a decimal literal")
        from .normalizers import parse_money

        text = str(parse_money(text))
        if not re.fullmatch(_DECIMAL_PATTERN, text):
            raise ValueError("unrecognized money value")
    try:
        number = Decimal(text.replace(",", ""))
    except InvalidOperation as exc:
        raise ValueError("invalid decimal") from exc
    if not number.is_finite():
        raise ValueError("non-finite number")
    return number


def is_numeric_literal(value: Any, *, money: bool = False) -> bool:
    """``numeric_value`` 的布尔形式（不抛异常）。"""
    try:
        numeric_value(value, money=money)
    except (TypeError, ValueError):
        return False
    return True


__all__ = ["is_numeric_literal", "numeric_value"]
