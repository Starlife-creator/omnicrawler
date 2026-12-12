"""JSONPath 语法的**不支持项**登记、判定与分词（叶子模块，2026-11-28）。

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

★ 2026-12-12（维护者审查 PR #209）：判定与分词合成**一个函数**（`split_path`），
三个消费者（提取引擎 / 在线校验器 / 配置校验）都只读它。审查时实测的两处偏差：

- 「不支持语法」按**整条路径**做子串匹配 ⇒ 引号键里的内容也被当成语法：
  `$['a..b']`、`$['a]b']` 这类合法路径被拒 —— 引擎自己实现的新语法，引擎自己拒绝；
- 方括号外的 `]` 既不前进也不报错 ⇒ 分词循环原地打转，采集线程 100% CPU 空转。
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
#:   实现落在本模块的 `split_path()`：方括号先整段取出再按内容分类，
#:   不再被点号二次切碎。
UNSUPPORTED_JSON_PATH_SYNTAX: tuple[tuple[str, str], ...] = (
    ("..", "递归搜索 '..' 不受支持，请用 '.' 逐层导航（例如 $.data.items[*].title）"),
    ("[?(", "过滤条件 '[?(...)]' 不受支持，请改用字段提取后再筛选"),
)

#: 登记表是报文的唯一来源：分词里按 token 取，不另抄一份。
_UNSUPPORTED_MESSAGES = dict(UNSUPPORTED_JSON_PATH_SYNTAX)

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
#:   index -> str（**ASCII 数字串原文**：list 按 `int` 下标，dict 按原串当键命中）
#:   slice -> tuple[int | None, int | None, int | None]（start / stop / step）
#:
#: 用 `Any` 而不是 `object`：调用方会按 kind 直接使用 payload，`object` 会让
#: mypy 在每个使用点都要求先窄化，反而让真实类型错误淹没在噪声里。
Segment = tuple[str, Any]
SliceBound = tuple[int | None, int | None, int | None]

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
#: 切片：只认 ASCII 数字（`\d` 会把 `٣` 这类 Unicode 数字也收进来）。
_SLICE_SEGMENT = re.compile(r"^\[\s*(-?[0-9]*)\s*:\s*(-?[0-9]*)\s*(?::\s*(-?[0-9]*)\s*)?\]$")


def _unsupported(path: str, token: str) -> ValueError:
    """按登记表生成「不支持语法」的报错（报文格式自 2026-11-28 起不变）。"""
    return ValueError(f"JSONPath {path!r} 使用了不支持的语法：{_UNSUPPORTED_MESSAGES[token]}")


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


def _index_text(text: str) -> str | None:
    """数字段的判据：只认 **ASCII** 十进制数字串，返回**原文**（不转 int）。

    返回原文而不是 `int`：对 dict 要按原样比较数字键 —— `$.00` 取的是键 `00`，
    转成 `int` 再 `str` 会变成 `0` 去取键 `0`（引擎既有语义是原样命中）。

    非 ASCII 数字（`²`、`٣`）的 `str.isdigit()` 为真，但 `int('²')` 会抛、
    `int('٣')` 会静默当成 3 —— 一律按普通键名处理，不猜。
    """
    if not (text and text.isascii() and text.isdigit()):
        return None
    try:
        int(text)
    except ValueError:
        # 超长数字串：CPython 对 int(str) 设了位数上限。列表用不到这么大的下标，
        # 按字面量键名处理即可。
        return None
    return text


def _slice_bound(text: str, path: str) -> int | None:
    """切片段 → `int | None`（空串是缺省）。在这里转一次，引擎与校验器都不再各自转。"""
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        raise ValueError(f'JSONPath {path!r} 的切片下标超出可处理的位数') from None


def split_path(path: str) -> list[Segment]:
    """把路径切成 (kind, payload) 序列，kind 取 key / star / index / slice。

    引号键（`['a.b']` / `["a.b"]`）产出 `("key", <字面量>)`；
    切片（`[1:3]` `[:2]` `[::2]` `[-1:]`）产出 `("slice", (start, stop, step))`，
    三者已转成 `int | None`（与 Python 切片语义一致）。

    ★ 2026-12-12（维护者审查）：不支持语法与结构错误都在这里判 —— 引擎、在线
    校验器、配置校验读的是同一个函数。此前 `reject_unsupported_json_path` 对整条
    路径做子串匹配（误拒引号键里的 `..` / `[? (`），而 `]` 在方括号外既不前进也
    不报错（分词空转）。

    Raises:
        ValueError: 引擎不支持的语法（`..` / `[?(`）、方括号未闭合或多出 `]`、
            方括号内写法无法识别、切片步长为 0、路径首尾带空白、路径以 `.` 结尾。
    """
    if path != path.strip():
        raise ValueError(
            f'JSONPath {path!r} 首尾带空白；路径按原样求值，请去掉空白'
            "（键名本身含空白时用引号键，如 $[' a ']）"
        )
    # 只剥**一个**前导 `$`：`lstrip('$.')` 会把 `$.$date` 读成键 `date`。
    body = path[1:] if path.startswith('$') else path
    segments: list[Segment] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char == '[':
            match = _BRACKET_SEGMENT.match(body, index)
            if match is None:
                if body.startswith('[?(', index):
                    raise _unsupported(path, '[?(')
                raise ValueError(f'JSONPath {path!r} 的方括号未闭合')
            inner = body[index : match.end()]
            index = match.end()
            text = inner.strip()
            content = text[1:-1].strip()
            if content.startswith('?('):
                raise _unsupported(path, '[?(')
            if content == '*':
                segments.append(('star', None))
                continue
            if len(content) >= 2 and content[0] in ("'", '"') and content[-1] == content[0]:
                segments.append(('key', _unescape_quoted_key(content[1:-1])))
                continue
            sliced = _SLICE_SEGMENT.match(text)
            if sliced is not None:
                start = _slice_bound(sliced.group(1), path)
                stop = _slice_bound(sliced.group(2), path)
                step = _slice_bound(sliced.group(3), path)
                if step == 0:
                    raise ValueError(f'JSONPath {path!r} 的切片步长不能为 0')
                segments.append(('slice', (start, stop, step)))
                continue
            digits = _index_text(content)
            if digits is not None:
                segments.append(('index', digits))
                continue
            if content.startswith('-'):
                raise ValueError(
                    f'JSONPath {path!r} 的方括号内不支持负下标单索引（{inner}）；'
                    '取末尾元素请用切片，例如 [-1:]'
                )
            raise ValueError(f'JSONPath {path!r} 的方括号内写法无法识别: {inner}')
        if char == ']':
            # ★ 2026-12-12：此前这里既不前进也不报错，分词循环原地打转。
            raise ValueError(f"JSONPath {path!r} 意外的 ']'，请检查方括号配对")
        if char == '.':
            if body.startswith('..', index):
                raise _unsupported(path, '..')
            index += 1
            continue
        token_start = index
        while index < len(body) and body[index] not in '.[]':
            index += 1
        token = body[token_start:index]
        if token:
            # 点号后的纯数字 token 按**数组索引**解释（`title.0` 取列表首元素）。
            # 这是引擎的既有语义，`tests/unit/template/` 的契约用例依赖它；
            # 引号键 `['0']` 才是「字面量数字键」—— 两者刻意区分开。
            digits = _index_text(token)
            segments.append(('index', digits) if digits is not None else ('key', token))
    if body.endswith('.'):
        raise ValueError(f"JSONPath {path!r} 路径以 '.' 结尾，缺少字段名")
    return segments


def reject_unsupported_json_path(path: str) -> None:
    """对引擎不支持、或引擎无法解析的 JSONPath 写法抛 ValueError（带修复提示）。

    为什么不静默降级：`$..author` 被当成 `$.author` 时返回的是**顶层那一个**，
    而非空。用户看到有结果就不会怀疑，于是整份数据少了几层 —— 这类缺陷
    在导出后才被发现，而那时已经重跑过。

    ★ 2026-12-12：判据就是 `split_path()` 本身（根路径 `""` / `"$"` / `"."` 除外，
    它们按整份数据返回，不参与语法判定）。此前这里只做整条路径的子串匹配，
    既会误拒引号键里的 `..` / `[?(`，又漏掉「多一个 `]`」这类会让引擎空转的写法；
    配置校验（`core/config.py`）正是经由本函数把关，所以它必须与引擎同口径。

    注：引号键与数组切片自 2026-12-11 起已实现，不再走「不支持」判据。
    """
    if path in {"", "$", "."}:
        return
    split_path(path)
