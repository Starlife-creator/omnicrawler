"""S3.2.2 ③：消费方存在性测试——关键守卫/配置项必须有真实消费方，零消费即红。

性能约定（2026-09-21）：整棵 `src/omnicrawler` 源码树（417 文件 / 约 870 KB）在单个
测试 session 内只允许**读取一次、解析一次**，供全部 token 复用。

原实现把 `ast.parse(全仓源码)` 放在 `_usage()` 里，11 个 token 各自解析整棵源码树
（外加 `_source_text()` 被重复调用 3 次）——本地 Windows 实测 110.5s，占该文件总耗时的
97%，也占 CI `test (windows-latest)` 腿 pytest 总时长的约 7%。
`test_usage_never_reparses_the_source_tree` 是这件事的守卫。
"""

from __future__ import annotations

import ast
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[3] / "src" / "omnicrawler"

#: 必须有真实消费方的 token（守卫 / 配置项）。守卫用例与性能守卫共用同一份清单，
#: 避免两处漂移；注释保留原始出处编号。
TOKENS = (
    "safe_regex_search",          # S2.5.14 核心防护——必须被消费
    # `value_pattern` **已移出本清单**：它的消费方是 `pdfx` 的 config+validation，
    # 而那部分随 文档工作台迁入了插件（2026-11-17）。
    # 宿主侧不再有该配置键的消费方——这不是"零消费孤儿"，是**能力搬家**。
    # 插件侧的消费方由插件自己的测试覆盖（`document-workbench/tests/unit/pdf/`）。
    "history_max_entries",        # S3.2.1 ②：配置项消费方（settings+main 构造）
    "validate_ai_output",         # S3.2.1 ⑤：接入生产（ai_graph）
    "ai_audit_record",            # AI 审计（ai_task_designer）
    "seal_secret",                # S2.2.2 密封出口
    "pending_count",              # S2.5.37 增量统计
    "background_worker",          # S3.1.1 基类
    "NavIndex",                   # S3.1.2 导航常量
    "retry_after_cap_seconds",    # S2.5.9 配置项
    "partial_success",            # S2.4.1 状态
)


@lru_cache(maxsize=1)
def _source_text() -> str:
    """整仓 Python 源码拼接文本（**只供纯文本断言**，不参与 AST 统计）。

    为什么保留：`test_experimental_components_are_marked` 等用例只需要
    「文件里是否有某个中文标注」，用不着 AST。拼接本身只要 0.08 秒，
    昂贵的从来是 `ast.parse`（11.42 秒）。
    """
    texts: list[str] = []
    for path in SRC.rglob("*.py"):
        if "__pycache__" in str(path):
            continue
        try:
            texts.append(path.read_text(encoding="utf-8"))
        except OSError:
            continue
    return "\n".join(texts)


@lru_cache(maxsize=1)
def _candidate_files() -> tuple[Path, ...]:
    """**只返回文本里出现过任一 TOKEN 的文件**。

    ## 为什么不再拼接整仓

    原实现把 `src/omnicrawler` 下 **514 个文件、457 万字符**拼成一个大字符串，
    再 `ast.parse` 一次 —— 实测解析要 **11.42 秒**，是整条测试套件里最慢的一项
    （全量 5682 条总共才 246 秒，这一项占 4.6%）。

    而实际判据只关心 10 个 token 是否被消费。**纯文本扫描只要 0.133 秒**
    （86 倍差距），命中 49 个文件；只解析这 49 个文件总计 **0.237 秒**。

    ## 为什么不直接用文本扫描做判据

    文本扫描会把注释、docstring 续行、字符串里的同名符号误计为消费方 ——
    这正是原注释里写的「纯文档符号就能绕过守卫」。所以两阶段：
    **文本筛选（宽）→ AST 精确统计（严）**。

    文本筛选只会**多留**候选（子串命中），不会**漏掉**真消费方
    （AST 里的 Name/Attribute/Import 必然在其源码文本中出现该 token）。
    这个方向性是安全的：筛漏了会导致假红，筛宽了只是多解析几个文件。
    """
    candidates: list[Path] = []
    for path in SRC.rglob("*.py"):
        if "__pycache__" in str(path):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if any(token in text for token in TOKENS):
            candidates.append(path)
    return tuple(candidates)


@lru_cache(maxsize=1)
def _source_tree_index() -> tuple[tuple[ast.AST, ...], frozenset[int]]:
    """逐文件解析候选源码，返回 `(树元组, docstring 节点 id 集合)`。

    多棵树而非一棵：判据对每个 token 做 `ast.walk` 累计，
    逐文件结果与合并结果**等价**（walk 的并集等于并集的 walk）。
    """
    trees: list[ast.AST] = []
    doc_ids: set[int] = set()
    for path in _candidate_files():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError):
            continue
        trees.append(tree)
        doc_ids |= _docstring_nodes(tree)
    return tuple(trees), frozenset(doc_ids)


@pytest.fixture(scope="module")
def source_trees() -> tuple[ast.AST, ...]:
    """候选文件的 AST 元组（module 级只解析一次）。

    空元组等价于原实现的 `None`：用例仍**失败**并给出「无消费方」诊断，
    而不是退化成 fixture 错误。
    """
    trees, _doc_ids = _source_tree_index()
    return trees


@pytest.fixture(scope="module")
def doc_nodes() -> frozenset[int]:
    """docstring 常量节点 id 集合。树在本 module 内常驻 ⇒ 节点 id 稳定有效。"""
    _trees, doc_ids = _source_tree_index()
    return doc_ids


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """收集作为 docstring 的字符串常量节点 id（模块/函数/类首条语句）。"""
    doc_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr):
                value = body[0].value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    doc_nodes.add(id(value))
    return doc_nodes


def _usage(
    trees: tuple[ast.AST, ...] | None,
    doc_nodes: frozenset[int],
    token: str,
) -> int:
    """统计 token 在**已解析**源码树中的真实引用次数（AST，排除注释与 docstring）。

    原行扫描会把内联注释/docstring 续行/字符串里的同名符号误计为消费方，
    导致「零消费即红」守卫可被纯文档符号绕过（P1-4）。AST 统计：
    - ast.Name / ast.Attribute（标识符引用，含函数/属性/类名）
    - 非 docstring 的字符串常量（覆盖 value_pattern 等配置键字面量）

    树与 docstring 集合由 `source_tree` / `doc_nodes` fixture 提供 ⇒ 本函数**不得**
    再自行 `ast.parse`，否则 11 个 token 会各自重解析一遍整仓源码。
    """
    if not trees:
        return 0
    count = 0
    for tree in trees:
        count += _usage_in_tree(tree, doc_nodes, token)
    return count


def _usage_in_tree(tree: ast.AST, doc_nodes: frozenset[int], token: str) -> int:
    """单棵树内的 token 引用计数（`_usage` 的逐文件实现）。"""
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == token:
            count += 1
        elif isinstance(node, ast.Attribute) and node.attr == token:
            count += 1
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            # 模块导入是真实引用：token 出现在任一导入名/模块路径的路径段中
            names = [alias.name for alias in node.names]
            if isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
            if any(token in n.split(".") for n in names if n):
                count += 1
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value == token
            and id(node) not in doc_nodes
        ):
            count += 1
    return count


@pytest.mark.parametrize("token", TOKENS)
def test_guard_or_config_has_consumer(
    source_trees: tuple[ast.AST, ...], doc_nodes: frozenset[int], token: str,
) -> None:
    assert _usage(source_trees, doc_nodes, token) >= 1, f"{token} 无消费方（零消费孤儿）"


def test_usage_never_reparses_the_source_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    """性能守卫：`_usage` 只能消费传入的树，不得自行 `ast.parse`。

    反向断言：把 `ast.parse(...)` 放回 `_usage` 后本用例必须转红；
    若仍为绿，说明守卫没有落在真正的重解析路径上。

    故意用**极小合成树**而非整仓 `source_tree`：被断言的性质（不重复解析）与树的大小
    无关，用小树可让守卫自身接近零成本，不必再 walk 一遍 417 个文件的 AST。
    """
    calls: list[int] = []
    real_parse = ast.parse

    def counting_parse(*args: Any, **kwargs: Any) -> ast.AST:
        calls.append(1)
        return real_parse(*args, **kwargs)

    # `_usage` 现在接收**树元组**（两阶段筛选后逐文件解析的结果）。
    # 用单元素元组即可断言同一性质：它只消费传入的树，不自己 parse。
    tiny_tree = real_parse("value_pattern = None")  # 用真实 parse 构造，不计入 calls
    monkeypatch.setattr(ast, "parse", counting_parse)
    for token in TOKENS:
        _usage((tiny_tree,), frozenset(), token)
    assert calls == [], (
        f"`_usage` 重复解析了 {len(calls)} 次；应只消费 source_tree fixture 提供的树"
    )


def test_deprecated_archives_still_importable() -> None:
    from omnicrawler.fetching.archives import ArchiveLimits, safe_extract_archive  # noqa: F401

    assert callable(safe_extract_archive)
    assert callable(ArchiveLimits)
    assert "已废弃" in _source_text()


def test_experimental_components_are_marked() -> None:
    """「实验性」标注必须钉在**真实对象**上，不是「整棵树里有这个中文词」。

    ★ 2026-12-05 修：原断言是 `"实验性" in _source_text()`，而注释点名的三个对象
    （AIGraphExtractor / ProxyRotator / apply_to_playwright_context）里后两个随
    `fetching/stealth_enhanced.py` 一起归档删除了 —— 断言却**照样绿**，因为
    `extraction/ai_graph.py` 里的「实验性」还在。字符串存在性代理不了「标注存在」：
    只要树里任何一处有这个词它就通过。

    现在按 AST 钉真实对象：`AIGraphExtractor` 类必须存在，且它的 docstring 含「实验性」。
    """
    ai_graph = SRC / "extraction" / "ai_graph.py"
    assert ai_graph.is_file(), f"找不到 {ai_graph}"
    tree = ast.parse(ai_graph.read_text(encoding="utf-8"), filename=str(ai_graph))
    classes = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
    assert "AIGraphExtractor" in classes, (
        f"AIGraphExtractor 类不存在了（现有类：{sorted(classes)}）"
    )
    docstring = ast.get_docstring(classes["AIGraphExtractor"]) or ""
    assert "实验性" in docstring, (
        f"AIGraphExtractor 的 docstring 丢了「实验性」标注：{docstring[:80]!r}"
    )


def test_removed_identity_spoofing_modules_are_gone() -> None:
    """指纹伪造三件套必须**真的不在树上**（删除是收敛判据，不是可选项）。

    反向断言：这三个模块一旦被加回来，这条必须红。
    """
    for relative in (
        "fetching/stealth_enhanced.py",
        "fetching/tls_impersonator.py",
        "fetching/captcha_ocr.py",
    ):
        path = SRC / relative
        assert not path.exists(), (
            f"{relative} 被加回来了 —— 它属「伪造一个不存在的设备/身份」，"
            "不是呈现层修正；原文在 旧代码留档/_removed-2026-12-05-identity-spoofing/"
        )


def test_deprecated_archives_marking_is_real() -> None:
    """archives.py 的「已废弃」标注钉在真实模块上。"""
    archives = SRC / "fetching" / "archives.py"
    assert archives.is_file(), f"找不到 {archives}"
    assert "已废弃" in archives.read_text(encoding="utf-8")
