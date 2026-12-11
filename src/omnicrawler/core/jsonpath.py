"""JSONPath 子集引擎 + 在线验证（批 A-1）。

设计决策（A-1）：
- 提取引擎（``extraction.extractors.json_path``）实际支持的子集为：
  ``$`` 根、``.key`` 属性、``[n]`` 数组索引、``[*]`` 数组展开（裸 key 亦允许，
  兼容 ``sources`` 内部的 ``links.next.href`` 用法）。
- 帮助文档宣传的 ``..`` 递归、``[?(...)]`` 过滤、``[a:b]`` 切片、``['key']`` 引号键
  当前**不被引擎支持**（引擎静默按 key 导航、或直接丢弃方括号，结果为空却无提示）。
  本模块的 compile_path 对这些语法显式抛出 JsonPathSyntaxError，让「在线验证」
  如实反映引擎能力，避免「验证通过但提取为空」的困惑。
- ★ 2026-12-11：引号键与切片此前**只有校验器拒绝、引擎静默返回空**，两边口径
  不一致。现由 ``core/json_path_syntax.py`` 的同一份登记表统一拦截（引擎与
  配置校验共用），本模块继续按自己的 token 语义给出更具体的修复提示。
- 求值逻辑与提取引擎逐 token 等价（见 test_jsonpath 的等价性用例），
  本模块**不迁移**提取引擎（最小改动），仅提供严格校验 + 样本验证。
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
    raw = path.strip()
    if raw in {"", "$", "."}:
        return ()
    if raw.startswith("$"):
        body = raw[1:]
    else:
        body = raw
    if ".." in body:
        raise JsonPathSyntaxError("递归搜索 '..' 暂不支持，请改用 '.' 逐层导航（如 $.data.list[0].title）")
    if "[?(" in body:
        raise JsonPathSyntaxError("过滤条件 '[?(...)]' 暂不支持")
    if body.endswith("."):
        raise JsonPathSyntaxError("路径以 '.' 结尾，缺少字段名")
    # 配对判据分两种情形，报文不同：多出来的 `]`（意外出现）与缺失 `]`（未闭合）。
    # 只看首尾会漏掉 `$.a]` 这类「中途多一个」的写法（实测踩到过）。
    closing = body.count("]")
    opening = body.count("[")
    if closing > opening:
        raise JsonPathSyntaxError("意外的 ']'，请检查方括号配对")
    if body.endswith("[") or closing < opening:
        raise JsonPathSyntaxError("缺少 ']'：方括号索引未闭合")
    try:
        segments = split_path(path)
    except ValueError as exc:
        raise JsonPathSyntaxError(str(exc)) from exc
    tokens: list[str] = []
    for kind, payload in segments:
        if kind == "star":
            tokens.append("*")
        elif kind == "index":
            tokens.append(str(payload))
        elif kind == "slice":
            start, stop, step = payload
            # 统一成 ``a:b`` 或 ``a:b:c``：``step`` 缺省时省略末段，
            # 不写出字面量 ``None``（那会让 token 看起来像路径的一部分）。
            tokens.append(f"{start}:{stop}" + (f":{step}" if step else ""))
        else:
            tokens.append(str(payload))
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
                if isinstance(item, list) and 0 <= payload < len(item):
                    next_values.append(item[payload])
                elif isinstance(item, dict) and str(payload) in item:
                    # B05-026：数字 token 对 list 按索引、对 dict 按数字键双命中——
                    # 与引擎语义一致，属预期行为，非 bug。
                    next_values.append(item[str(payload)])
            elif kind == "slice":
                if isinstance(item, list):
                    start, stop, step = payload
                    next_values.extend(
                        item[
                            slice(
                                int(start) if start else None,
                                int(stop) if stop else None,
                                int(step) if step else None,
                            )
                        ]
                    )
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
        "  .key                 访问属性（$.data.title）\n"
        "  [n]                  数组索引（$.list[0]）\n"
        "  [*]                  全部数组元素（$.list[*].title）\n"
        "  ['key'] / [\\\"key\\\"]  字面量键名（键含点、方括号、空格时必须用它，\n"
        "                       如 $['a.b']；点号写法会把 a.b 当成两层）\n"
        "  [a:b] / [:b] / [::c] 数组切片（Python 语义，负下标可用，如 $.rows[-2:]）\n"
        "暂不支持（验证会报错）:\n"
        "  .. 递归搜索、[?(...)] 过滤条件"
    )


__all__ = [
    "JsonPathSyntaxError",
    "JsonPathValidation",
    "compile_path",
    "json_path",
    "validate",
    "describe_syntax",
]
