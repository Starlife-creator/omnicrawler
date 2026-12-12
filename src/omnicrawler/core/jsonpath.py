"""JSONPath 子集引擎 + 在线验证（批 A-1）。

设计决策（A-1）：
- 提取引擎（``extraction.extractors.json_path``）实际支持的子集为：
  ``$`` 根、``.key`` 属性、``[n]`` 数组索引、``[*]`` 数组展开（裸 key 亦允许，
  兼容 ``sources`` 内部的 ``links.next.href`` 用法）。
- 引擎与校验器共用 ``core/json_path_syntax.py`` 的同一份语法登记表：``..`` 递归、
  ``[?(...)]`` 过滤、负索引 ``[-1]`` 等不支持写法一律抛 JsonPathSyntaxError。
- `['key']` 引号键与 `[a:b]` 数组切片自 2026-12-11 起已实现（此前只有校验器
  拒绝、引擎静默返回空）。
- ★ 2026-12-12（维护者审查）：语法判据不再由本模块自持 —— 分词与判定都交给
  ``split_path()``，本模块只把段序列转成 token，并把 ValueError 转成
  JsonPathSyntaxError，避免「验证通过但提取为空」。
- 求值逻辑与提取引擎共用 `split_path()` 的段序列（见 test_jsonpath 的一致性用例），
  本模块只提供严格校验 + 样本验证。
- 无第三方依赖（不引 jmespath），自包含。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .json_path_syntax import split_path
from .safe_data import safe_json_loads


class JsonPathSyntaxError(ValueError):
    """JSONPath 语法错误（含人类可读的修复提示）。"""


@dataclass(slots=True)
class JsonPathValidation:
    """单次验证结果。

    Attributes:
        ok: 语法是否通过（样本 JSON 无效时亦为 False）。
        error: ok=False 时的错误说明。
        matches: 有样本且语法通过时，匹配条数；无样本时为 None。
        sample_values: 有样本时最多 max_samples 条匹配值。
        path: 被验证的表达式。
    """

    ok: bool
    path: str = ""
    error: str = ""
    matches: int | None = None
    sample_values: list[Any] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "path": self.path,
            "error": self.error,
            "matches": self.matches,
            "sample_values": self.sample_values,
        }



def compile_path(path: str) -> tuple[str, ...]:
    """严格分词 + 语法校验。

    Returns:
        token 序列：字面量键为原串；通配展开为 "*"；数组索引为数字串；
        切片为 "start:stop:step"（缺省段留空的原始写法）。形态与提取引擎兼容。

    Raises:
        JsonPathSyntaxError: 语法不支持或非法（含位置与修复提示）。

    ★ 2026-12-11：分词改为复用 ``json_path_syntax.split_path()`` —— 与引擎同一份。
      此前这里自带一套方括号解析，新语法（引号键 / 切片）只在引擎支持时，
      就会造出「校验说不行、运行说行」的分裂，正是本模块要避免的。
    """
    if path in {"", "$", "."}:
        return ()
    # ★ 2026-12-12（维护者审查）：语法判定全部交给 split_path。此前的整串判据
    #   （`".." in body`、方括号计数）会把引号键里的 `..` / `]` / `[` 当成语法，
    #   误拒 `$['a..b']` 这类合法路径；而 `$.a]` 虽被计数拦住，引擎与配置校验却
    #   都不走这里，分词会原地打转。
    try:
        segments = split_path(path)
    except ValueError as exc:
        raise JsonPathSyntaxError(str(exc)) from exc
    tokens: list[str] = []
    for kind, payload in segments:
        if kind == "star":
            tokens.append("*")
        elif kind == "index":
            # 原始数字串：dict 的数字键按原样命中（`$.00` -> 键 `00`，不是 `0`）。
            tokens.append(payload)
        elif kind == "slice":
            start, stop, step = payload
            # 统一成 ``a:b`` 或 ``a:b:c``：``step`` 缺省时省略末段，
            # 不写出字面量 ``None``（那会让 token 看起来像路径的一部分）。
            head = f"{'' if start is None else start}:{'' if stop is None else stop}"
            tokens.append(head + (f":{step}" if step is not None else ""))
        else:
            tokens.append(payload)
    return tuple(tokens)



def json_path(value: Any, path: str) -> list[Any]:
    """按 JSONPath 子集求值，语义与 extraction.extractors.json_path 一致。

    根路径（``""`` / ``"$"`` / ``"."``）返回 ``[value]``；无匹配返回空列表（不抛异常）。

    ★ 2026-12-11：改为直接复用 ``split_path()`` 的段序列求值。此前这里按
    **扁平 token**（字符串）做二次判断，于是切片 token（``"1:3"``）落进了
    普通键分支、静默返回空 —— 引擎支持、校验器不支持。两条路径现在共用
    同一份分词与同一套 kind 分支，从构造上不会再分叉。
    """
    tokens = compile_path(path)
    if not tokens:
        return [value]
    current: list[Any] = [value]
    for kind, payload in split_path(path):
        next_values: list[Any] = []
        for item in current:
            if kind == "star":
                if isinstance(item, list):
                    next_values.extend(item)
            elif kind == "index":
                if isinstance(item, list):
                    position = int(payload)
                    if 0 <= position < len(item):
                        next_values.append(item[position])
                elif isinstance(item, dict) and payload in item:
                    # B05-026：数字 token 对 list 按索引、对 dict 按数字键双命中——
                    # 与引擎语义一致，属预期行为，非 bug。
                    # 数字键按**原始数字串**命中（`$.00` 取键 `00`）。
                    next_values.append(item[payload])
            elif kind == "slice":
                if isinstance(item, list):
                    next_values.extend(item[slice(*payload)])
            elif isinstance(item, dict) and payload in item:
                next_values.append(item[payload])
        current = next_values
    return current


def validate(
    expression: str,
    sample: Any = None,
    *,
    max_samples: int = 5,
) -> JsonPathValidation:
    """在线验证：语法校验 + 可选样本试运行。

    Args:
        expression: JSONPath 表达式。
        sample: 待验证样本——已解析对象（dict/list）或 JSON 字符串/bytes。
            为 None 时仅做语法校验。
        max_samples: 结果中保留的最大匹配值条数。

    Returns:
        JsonPathValidation。
    """
    result = JsonPathValidation(ok=False, path=expression)
    try:
        compile_path(expression)
    except JsonPathSyntaxError as exc:
        result.error = str(exc)
        return result
    result.ok = True
    if sample is None:
        return result
    payload = sample
    if isinstance(sample, (str, bytes)):
        payload = safe_json_loads(sample, default=None)
        if payload is None:
            result.ok = False
            result.error = "JSON 样本无法解析，请检查粘贴内容是否为合法 JSON"
            return result
    values = json_path(payload, expression)
    result.matches = len(values)
    result.sample_values = values[:max_samples]
    return result


def describe_syntax() -> str:
    """支持范围说明（供 GUI 验证对话框与帮助页展示）。"""
    return (
        "支持语法:\n"
        "  $                    根对象\n"
        "  .key                 访问属性（$.data.title；裸 key 也可，如 data.title）\n"
        "  [n]                  数组索引（$.list[0]）\n"
        "  [*]                  全部数组元素（$.list[*].title）\n"
        "  ['key'] / [\\\"key\\\"]  字面量键名（键含点、方括号、空格时必须用它，\n"
        "                       如 $['a.b']；点号写法会把 a.b 当成两层）\n"
        "  [a:b] / [:b] / [::c] 数组切片（Python 语义，负下标可用，如 $.rows[-2:]）\n"
        "暂不支持（验证会报错）:\n"
        "  .. 递归搜索、[?(...)] 过滤条件、[-1] 负下标单索引\n"
        "注意：路径按原样求值 —— 首尾不能带空白；数字下标只认 ASCII 数字。"
    )


__all__ = [
    "JsonPathSyntaxError",
    "JsonPathValidation",
    "compile_path",
    "json_path",
    "validate",
    "describe_syntax",
]
