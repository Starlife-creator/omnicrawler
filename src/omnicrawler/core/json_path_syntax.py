"""JSONPath 语法的**不支持项**登记与判定（叶子模块，2026-11-28）。

## 为什么单独拆出来

这份判定有两个消费者，而它们的依赖预算完全不同：

| 消费者 | 需要的东西 | 不能拉的依赖 |
|---|---|---|
| `extraction/extractors.py` | 判定 + 求值 | — |
| `core/config.py`（配置校验）| **只**判定 | bs4 / lxml / defusedxml |

把判定留在 `extractors.py` 里，配置校验就得为一个字符串检查拉进整个 DOM 解析栈；
而配置校验是 `validate` / GUI 加载 / 模板渲染的必经之路。

## 单一真源

`extractors.py` 从这里 **re-export**，所以两个消费者读的是同一份登记表 ——
不会出现「校验说行、运行时说不行」。
"""

from __future__ import annotations

import re
from typing import Any

#: 引擎**不支持**的 JSONPath 语法（静默当成 `.` 处理会得出**错误结果**）。
#:
#: ★ 2026-11-28 修：`$..author` 此前被分词成 `["author"]`（`..` 与 `.` 同样被跳过），
#:   于是它只命中**顶层** author，而不是递归命中所有层。用户看到非空结果，
#:   会以为递归搜索生效了 —— 这是**假阳性**，比返回空更糟。
#:
#: ★ 2026-12-11：引号键与数组切片**已实现**，从本表移除。
#:
#:   在此之前它们与 `..` 一样被静默吞掉（`['data']` 被当成字面量键名去查、
#:   `[1:3]` 整个方括号被丢弃），而校验器一直拒绝 —— 两边口径不一致。
#:   第一阶段先把「静默返回空」改成「显式拒绝」；本阶段补上实现，两条路径
#:   现在都真正可用：
#:
#:   - `$['a.b']`        字面量键名（含点、空格、冒号等无法用点号表达的键）
#:   - `$.rows[1:3]`     数组切片（同样是 Python 风格：`[:2]` `[0:]` `[::2]` `[-1:]`）
#:
#:   实现落在引擎的分词器（`extraction/extractors.py` 的 `_split_path()`）：
#:   方括号先整段取出再按内容分类，不再被点号二次切碎。
UNSUPPORTED_JSON_PATH_SYNTAX: tuple[tuple[str, str], ...] = (
    ("..", "递归搜索 '..' 不受支持，请用 '.' 逐层导航（例如 $.data.items[*].title）"),
    ("[?(", "过滤条件 '[?(...)]' 不受支持，请改用字段提取后再筛选"),
)


def reject_unsupported_json_path(path: str) -> None:
    """对**引擎不支持**的 JSONPath 语法抛 ValueError（带修复提示）。

    为什么不静默降级：`$..author` 被当成 `$.author` 时返回的是**顶层那一个**，
    而非空。用户看到有结果就不会怀疑，于是整份数据少了几层 —— 这类缺陷
    在导出后才被发现，而那时已经重跑过。

    注：引号键与数组切片自 2026-12-11 起已实现，不再走本判据。
    """
    for token, message in UNSUPPORTED_JSON_PATH_SYNTAX:
        if token in path:
            raise ValueError(f"JSONPath {path!r} 使用了不支持的语法：{message}")

# ── 分词：引擎与校验器的**单一真源** ─────────────────────────────
#
# 2026-12-11 引入引号键与切片后，分词不再是「按 . 和 [] 切」那么简单：
# 方括号内的点不是分隔符（`['a.b']` 是一个键）、切片里的冒号也不是。
# 引擎（`extraction/extractors.py`）与校验器（`core/jsonpath.py`）此前各写
# 一套正则，新语法一旦只在一边支持，就会回到「校验说行、运行说不行」——
# 这正是本模块开篇要避免的分裂。故把分词放在这里，两边共用。

#: 段类型：字面量键 / 通配展开 / 数组索引 / 切片。
#:
#: payload 的取值按 kind 决定：
#:   key   -> str（字面量键名）
#:   star  -> None
#:   index -> int
#:   slice -> tuple[str, str, str]（start / stop / step，空串表示缺省）
#:
#: 用 `Any` 而不是 `object`：调用方会按 kind 直接使用 payload，`object` 会让
#: mypy 在每个使用点都要求先窄化，反而让真实类型错误淹没在噪声里。
Segment = tuple[str, Any]
SliceBound = tuple[str, str, str]

#: 方括号段：优先整体吃掉**引号内的任意字符**（允许点、方括号、冒号），
#: 其次才按「不含引号」的普通段匹配。顺序很关键 —— 若先允许 `[` 出现在
#: 段内，`['a[b]']` 会在第一个 `]` 处截断（真实缺陷，2026-12-11 实测踩到）。
_BRACKET_SEGMENT = re.compile(
    r"""\[\s*(?:
    '(?:[^'\\]|\\.)*'      # 单引号键：内部任意字符（含 [ ] . :），支持反斜杠转义
    | "(?:[^"\\]|\\.)*"    # 双引号键：同上
    | [^\[\]]*                # 其它：数字 / 切片 / *
    )\s*\]""",
    re.VERBOSE,
)
_SLICE_SEGMENT = re.compile(r"^\[\s*(-?\d*)\s*:\s*(-?\d*)\s*(?::\s*(-?\d*)\s*)?\]$")


def _unescape_quoted_key(raw: str) -> str:
    """还原引号键内部的转义（只认单引号、双引号、反斜杠）。"""
    out: list[str] = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == '\\' and index + 1 < len(raw):
            nxt = raw[index + 1]
            if nxt in ("'", '"', '\\'):
                out.append(nxt)
                index += 2
                continue
        out.append(char)
        index += 1
    return ''.join(out)


def split_path(path: str) -> list[Segment]:
    """把路径切成 (kind, payload) 序列，kind 取 key / star / index / slice。

    引号键（`['a.b']` / `["a.b"]`）产出 `("key", <字面量>)`；
    切片（`[1:3]` `[:2]` `[::2]` `[-1:]`）产出 `("slice", (start, stop, step))`，
    三者为**字符串**（可能为空 ⇒ 运行时解释为 None，与 Python 切片一致）。

    Raises:
        ValueError: 方括号未闭合或内容无法识别。
    """
    segments: list[Segment] = []
    body = path.lstrip('$.')
    index = 0
    while index < len(body):
        char = body[index]
        if char == '[':
            match = _BRACKET_SEGMENT.match(body, index)
            if match is None:
                raise ValueError(f'JSONPath {path!r} 的方括号未闭合')
            inner = body[index : match.end()]
            index = match.end()
            text = inner.strip()
            if text == '[*]':
                segments.append(('star', None))
                continue
            if len(text) >= 3 and text[1] in ("'", '"') and text[-2] == text[1]:
                segments.append(('key', _unescape_quoted_key(text[2:-2])))
                continue
            sliced = _SLICE_SEGMENT.match(text)
            if sliced is not None:
                segments.append(('slice', (sliced.group(1), sliced.group(2), sliced.group(3))))
                continue
            bare = text[1:-1].strip()
            if bare.isdigit():
                segments.append(('index', int(bare)))
                continue
            raise ValueError(f'JSONPath {path!r} 的方括号内写法无法识别: {inner}')
        if char == '.':
            index += 1
            continue
        start = index
        while index < len(body) and body[index] not in '.[]':
            index += 1
        token = body[start:index]
        if token:
            # 点号后的纯数字 token 按**数组索引**解释（`title.0` 取列表首元素）。
            # 这是引擎的既有语义，`tests/unit/template/` 的契约用例依赖它；
            # 引号键 `['0']` 才是「字面量数字键」—— 两者刻意区分开。
            segments.append(('index', int(token)) if token.isdigit() else ('key', token))
    return segments
