"""自然语言任务编译器。

两层实现：
1. 确定性本地解析 — 始终可用，处理常见中文需求
2. AI 任务设计助手 — 当 AI provider 配置可用时，提供完整的智能分析和追问

安全保证：
- AI 不可用时仍可使用本地解析创建任务
- AI 不会自行扩大域名、关闭安全策略或写入凭据
- 所有 AI 输出经过 Schema 校验和安全性检查
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from ..core.config import SOURCE_KINDS
from .ux_service import QUICK_INTENTS, QuickTaskDraft, draft_quick_task

#: 裸域名（清单/对话里最常见的写法：「抓取 books.toscrape.com 的书名」）。
#:
#: ★ 2026-11-26 修正：原正则只认 `https?://`，于是**不带协议**的域名被当成"没有 URL"，
#:   整条需求落到 `ambiguous` 分支、URL 变成 `file:///placeholder`，字段与输出格式
#:   全部丢失且 **warnings 为空**。实测 26 条清单式需求里有 24 条是裸域名写法 ——
#:   这个缺口不是边缘情况，而是主路径。
#:
#: 只认**已知 TLD**，且要求前面不是路径/单词片段（`(?<![\w./-])`）：
#: 宁可漏掉生僻后缀，也不要把 `data.csv` / `README.md` 当成域名。
_TLD = r"(?:com|org|net|io|dev|cn|co|uk|de|live|pro|me|ai|app|site|xyz|info|biz|tv|cc|us|edu|gov)"
_BARE_URL = re.compile(
    r"(?<![\w./-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+" + _TLD + r"(?::\d+)?(?:/[^\s，。；;]*)?",
    re.IGNORECASE,
)
_URL = re.compile(
    r"(?:https?://[^\s，。；;]+)|(?:" + _BARE_URL.pattern + r")", re.IGNORECASE
)
_FILE_EXT = re.compile(r"(?:^|\s)([\w\-/\\]+\.(?:pdf|docx?|xlsx?|pptx?|txt|csv|扫描件))", re.IGNORECASE)
# 本地路径分支加 (?<![\w:]) 前置断言，避免把 ftp://host/x 里的 p://host/x 误当本地路径
_FILE_PATH = re.compile(r"((?<![\w:])[A-Za-z]:[/\\][^\s，。；;]+|[~/][^\s，。；;]+)", re.IGNORECASE)
# 统一的引号主题词提取（PDF 与爬虫分支共用，支持弯引号/直引号/中文书名号）
_QUOTED = re.compile(r"“([^”]+)”|\"([^\"]+)\"|「([^」]+)」|『([^』]+)』")

# ── 需求语义提取（走查 R3.3 / R4.1） ──────────────────────────────────────
#
# 背景（0.13.0 实测）：字段清单、「按价格从低到高排序」、「统计每个用户的帖子数」、
# 「点击年份 2015 等待 AJAX」在旧实现里**全部丢失，且 `warnings` 为空**。
# 下面三组提取器的取向是**宁可少取、不可取垃圾**（与项目既有的"歧义不猜"一致）：
# 拿不准的 token 直接不取，而不是把一个像句子的字符串塞进字段名。

#: 「抓取 / 采集 / 获取 …」之后通常跟字段列举
_FIELD_VERBS = ("抓取", "采集", "获取", "提取", "抽出", "导出")
#: 字段列举的终止标志（句读，或紧随其后的下一步动作）
_FIELD_LIST_END = re.compile(r"[。；;\n]|输出|导出|保存到|保存为|并|然后|接着|，按|,按")
#: 宾语前置的动词形态（「把 … 抓下来」/「将 … 采集下来」）。
#: 与 `_FIELD_VERBS` 分开列，是因为它们要往**前**找字段，而不是往后。
_FIELD_REVERSED_VERBS = ("抓下来", "抓取下来", "采集下来", "获取下来", "提取出来", "抓回来", "导出来")
#: 列举前的量词 / 归属前缀（"该标签下所有" / "全部 50 页书籍的" 之类）。
#: ★ 每个分支都必须含**具体 token**：写成"全可选"的正则（各部分都带 `?`）会永远匹配 ——
#: `finditer` 在空匹配之后会立刻扩成 1 个字符，`re.sub` 于是把字段名的首字吃掉
#: （实测 `标题` → `题`）。
_QUANT_PREFIX = re.compile(
    r"^(?:"
    r"(?:该|本|这)[^，。；：、]{0,10}?(?:下|中|里|内)(?:的)?(?:所有|全部|每个|各)?"
    r"|(?:所有|全部|每个|各)"
    r"|前\s*\d+\s*个?"
    r"|全部\s*\d+\s*页[^，。；：、]{0,6}?的"
    r")"
)
_FIELD_SPLIT = re.compile(r"[、,，]|和|以及|与")
#: 单个字段名的长度上限 —— 超过基本说明它是半句话，不是字段名
_FIELD_MAX_LEN = 6
#: 这些词出现在 token 里说明它是**处理描述**（"去除货币符号"/"转换为数字"），不是字段名
_FIELD_TOKEN_REJECT = (
    "去除", "转换", "清洗", "归一", "格式化", "去重", "排序", "统计", "分组", "归档", "下载",
    # ★ 2026-11-26：这些是**动作**，不是字段。实测把「要翻页」「滚动加载」当成了字段名，
    #   于是确认单上写着"字段内容：名称、价格、要翻页"——用户看到会当场失去信任。
    "翻页", "滚动", "加载", "点击", "登录", "抓取", "采集", "获取", "提取",
)

#: 需求里的「后处理」意图。★ 每一项必须**恰好**落进下面两张表之一：
#: 已能做的进 `_POST_PROCESSING_ROUTES`（给出去处、**不进 unsupported**），
#: 还做不到的进 `_DEMAND_GAP_GROUPS`（如实进 unsupported + 给去处）。
#: 两边都不进＝需求被静默丢掉；两边都进＝对同一件事既说能做又说做不到。完整性由测试钉住。
_POST_PROCESSING_RULES: tuple[tuple[str, str], ...] = (
    ("排序", r"排序|升序|降序|从低到高|从高到低|由低到高|由高到低"),
    ("分组", r"分组|归档|按[^，。；]{1,12}(?:分组|归类)"),
    ("聚合统计", r"统计|聚合|求和|合计|平均|均值|最高|最低|计数|次数|频率|分布"),
    ("交叉表", r"交叉表|透视表|分组统计表"),
    ("新旧对比", r"对比|差异|变价|变化列表"),
)
#: 需求里明确要求的交互 —— 同样不会自动发生（要人工录一次动作）。
#:
#: ★ 「滚动」**刻意不在此列**：R3.2 起自动路径已能产出 `scroll_bottom` 动作
#: （实测同一需求 10 → 100 条），把它写成"做不到"会是**假话**。
#: ★「点击(?!量|数|率|排行|榜)」的负向断言是为了 `点击量` 这类**字段名**不被误判成交互需求。
_INTERACTION_RULES: tuple[tuple[str, str], ...] = (
    ("点击", r"点击(?!量|数|率|排行|榜)|单击|点开|点选|点一下"),
    ("表单填写", r"填写|填入|提交表单|勾选|输入[^，。；]{0,8}(?:后|再|然后)|选择[^，。；]{0,8}(?:后|再|然后)"),
    ("iframe", r"iframe|内嵌框架|嵌套框架"),
)
#: ★ R5.1 落地后新增：**已经有对等能力**的后处理 → 可执行的去处。
#:
#: 这些项**不得**再进 `unsupported`（那是在说"做不到"，而 0.13.0 走查正是因为
#: "既有能力被说成没有"才立的 R4.1）。但同时**也不能只说"能做"** —— 必须给出命令，
#: 否则用户知道有功能却找不到入口，等于没接（§4.5：提示要能引导下一步）。
_POST_PROCESSING_ROUTES: dict[str, str] = {
    "排序": '`omnicrawler transform <源> <目标> --sort "列[:asc|:desc]" --confirm`',
    "分组": "`omnicrawler transform <源> <目标> --group-by <列> --agg count --confirm`",
    "聚合统计": '`omnicrawler transform <源> <目标> --group-by <列> --agg "sum(<列>):<别名>" --confirm`',
}
#: 「不会自动发生」的每一项 → **去处分组**。分组决定提醒里给出的下一步动作。
#:
#: ★ 完整性由测试钉住（每个规则名都必须显式登记在 routes 或本表里）：新加规则忘写去处
#: 会在 CI 里红，而不是让用户看到一句含糊的提醒。运行期取不到分组时落到
#: `_DEFAULT_GAP_GROUP` —— **宁可提醒得泛一点，也不让一句需求把解析整条打断**。
_DEMAND_GAP_GROUPS: dict[str, str] = {
    "交叉表": "post",
    "新旧对比": "compare",
    "点击": "interaction",
    "表单填写": "interaction",
    "iframe": "interaction",
}
_DEFAULT_GAP_GROUP = "post"
#: 分组 → 提醒的引导语（后半句接"：项目、项目"）。★ 每句都必须给出**可执行的去处**，
#: 只说"做不到"等于没说（§4.5：提示要能引导下一步）。
_DEMAND_GAP_ADVICE: dict[str, str] = {
    "post": "以下后处理当前还没有对等能力（多维交叉表可先用 --group-by 出长表再自行透视），"
    "需要你在导出结果后自行处理",
    "compare": "以下对比不会自动产出结果，可用 `omnicrawler compare-runs` 对比两次运行",
    "interaction": "以下交互不会由自动路径生成，可用 `omnicrawler record-actions` 录制动作后再运行",
}
#: 输出格式：命中即按需求**收窄**（旧实现恒为 xlsx+csv+jsonl 三种）。
#:
#: ★ 2026-11-26 修正：`jsonl` 与 `json` 必须是**两条**规则，且 jsonl 在前。
#:   原来写的是 `("json", r"\bjson\b|\bjsonl\b")` —— 用户说「存成 JSONL」，
#:   解析出来是 `("json",)`，而 `json` **不是**合法的 outputs 键（合法的是
#:   jsonl/csv/xlsx/parquet/duckdb）。两个消费方于是各说各话：`auto-analyze` 里
#:   有一句 `"jsonl" if item == "json" else item` 的临时补丁所以侥幸正确，
#:   而 GUI 序列化 `name in output_formats` 会把三种输出**全部**判成 false
#:   ⇒ 一个输出文件都不产出。同一个词在两处得到相反结果，就是「两份口径」。
_OUTPUT_FORMAT_RULES: tuple[tuple[str, str], ...] = (
    # 「JSON」与「JSONL」指向**同一个**产物：本项目只写 JSON Lines（`outputs.jsonl`），
    # 没有独立的 single-JSON 输出键。把 json 单列成 ("json", ...) 会造出一个不存在
    # 的格式名，必须在这里就收敛到 jsonl。
    ("jsonl", r"\bjsonl\b|\bndjson\b|json\s*lines|\bjson\b"),
    ("csv", r"\bcsv\b|逗号分隔|表格文件"),
    ("xlsx", r"\bexcel\b|\bxlsx\b|工作表"),
)
#: 需求里写明的页数（"全部 50 页" / "翻完 300 页"）
_PAGE_COUNT = re.compile(r"(?:全部|所有|共|翻完|一共)?\s*(\d{1,4})\s*页")
#: 草稿层页数界。★ **必须**与 `core/config.py` 的 `crawl.max_pages` 校验一致；由
#: `tests/unit/ai/test_config_patch_contract_r44.py` 直接读源码交叉核对
#: （「两处口径不许漂移」—— 这里放宽/收紧都会让草稿与配置校验各说各话）。
MIN_TASK_PAGES = 1
MAX_TASK_PAGES = 1_000_000


def _extract_requested_fields(request: str) -> tuple[str, ...]:
    """从「抓取 A、B 和 C」这类列举里取字段清单。

    只接受**长度 ≤ ``_FIELD_MAX_LEN`` 且不含动作词**的 token；否则宁可不取
    （把「该标签下所有引文」这种半句话当字段名，比少一个字段更糟）。

    ★ 2026-11-26 修正：补上**宾语在动词之前**的语序。
    原来的实现只在「动词 + 字段列举」这个方向扫描，于是这两种说法天差地别：

        抓取 <URL> 的语录和作者        → ("语录", "作者")   ✅
        把 <URL> 的语录和作者抓下来    → ()                 ❌ 静默丢失

    中文里后者一样常见（「把 X 抓下来」「将 X 采集下来」）。字段清单丢失后，
    下游 `align_requested_fields` 拿到空列表 ⇒ 直接返回**全部**自动推断字段，
    用户以为「我只要语录和作者」，实际拿到整张表。
    """
    request = _URL.sub("", request)
    request = re.sub(r"(?:前|仅|只)?[一二两三四五六七八九十百\d]+\s*页(?:名言|引文|商品|书籍|新闻)?", "", request)
    def _pick(window: str) -> tuple[list[str], bool]:
        """把一段候选文本切成字段名；取不出就用空列表（宁缺毋滥）。

        返回值第二项表示**这段字段名是从「…的 X」结构里切出来的** ——
        单项是否够格当字段，就靠它区分（见下面的 `_accept`）。
        """
        from_de_phrase = "的" in window
        if from_de_phrase:  # "全部 50 页书籍的标题、价格…" ⇒ 取"的"之后
            window = window[window.rfind("的") + 1:]
        picked: list[str] = []
        for part in _FIELD_SPLIT.split(window):
            token = _QUANT_PREFIX.sub("", part.strip()).strip(" 的了")
            token = re.sub(r"^(?:名言|引文|商品|书籍|新闻)(?=正文|标题|名称|作者|标签)", "", token)
            if not token or len(token) > _FIELD_MAX_LEN:
                continue
            if any(word in token for word in _FIELD_VERBS):
                continue
            if any(word in token for word in _FIELD_TOKEN_REJECT):
                continue
            picked.append(token)
        return picked, from_de_phrase

    def _accept(picked: list[str], from_de_phrase: bool) -> bool:
        """够不够格当字段清单。

        ★ 2026-11-26（用户裁定）：「单项不成列举，但单项可以成**单个**」。
        旧规则一律要求 ≥2 项，于是「抓取 <URL> 的价格」取不出字段 ——
        下游拿到空列表直接返回**全部**自动推断字段，用户以为只要一列、
        实际拿到整张表。

        新规则：单项也收，**但必须来自「…的 X」结构**。
        判据不是"长度看着像字段"——那样的宽松度会让「抓取 该标签下所有引文」
        这种半句话也被当成字段名。有「的」意味着用户明确说了"这个页面的 X"，
        结构上是确定的；没有「的」的单个名词跟在动词后面，语义太弱。
        """
        if len(picked) >= 2:
            return True
        return len(picked) == 1 and from_de_phrase

    # 方向一：动词在前（「抓取 A、B」）
    for verb in _FIELD_VERBS:
        for match in re.finditer(re.escape(verb), request):
            picked, from_de = _pick(_FIELD_LIST_END.split(request[match.end(): match.end() + 60])[0])
            if _accept(picked, from_de):
                return tuple(dict.fromkeys(picked))

    # 方向二：宾语在前（「把 A、B 抓下来」）。只在方向一取不到时才走这里 ——
    # 两种语序的判据强度不同，方向一有"动词紧邻列举"的结构线索，更可信。
    for verb in _FIELD_REVERSED_VERBS:
        for match in re.finditer(re.escape(verb), request):
            head = request[: match.start()]
            # 取动词前面最近的一小段（「把 <URL> 的 X 和 Y」已被 _URL 挖成空格）
            head = head[-40:]
            picked, from_de = _pick(head)
            if _accept(picked, from_de):
                return tuple(dict.fromkeys(picked))
    return ()


def _extract_post_processing(request: str) -> tuple[str, ...]:
    return tuple(name for name, pattern in _POST_PROCESSING_RULES if re.search(pattern, request))


_DEDUP_CLAUSE = re.compile(r"(?:按|以|用)\s*([^，。；,;\n]{1,60}?)\s*去重")


def _extract_dedup_keys(request: str) -> tuple[str, ...]:
    keys: list[str] = []
    for match in _DEDUP_CLAUSE.finditer(request):
        for token in _FIELD_SPLIT.split(match.group(1)):
            name = token.strip().strip("`'\"")
            if (name and len(name) <= 24 and name not in keys
                    and not any(word in name for word in _FIELD_TOKEN_REJECT)):
                keys.append(name)
    return tuple(keys)


def _extract_interaction_demands(request: str) -> tuple[str, ...]:
    """需求里明确要求的交互（点击 / 表单 / iframe）—— 见 :data:`_INTERACTION_RULES` 的边界说明。"""
    return tuple(name for name, pattern in _INTERACTION_RULES if re.search(pattern, request))


def _extract_output_formats(request: str) -> tuple[str, ...]:
    return tuple(name for name, pattern in _OUTPUT_FORMAT_RULES if re.search(pattern, request, re.I))


def _extract_page_count(request: str) -> int | None:
    match = _PAGE_COUNT.search(request)
    if match:
        return int(match.group(1))
    chinese = re.search(r"(?:前|仅|只|共|全部|所有)?\s*([一二两三四五六七八九十百]+)\s*页", request)
    if not chinese:
        return None
    digits = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
    total = current = 0
    for char in chinese.group(1):
        if char in digits:
            current = digits[char]
        else:
            total += (current or 1) * {"十": 10, "百": 100}[char]
            current = 0
    return total + current


def _demand_gap_warnings(names: Sequence[str]) -> tuple[str, ...]:
    """把「不会自动发生」的需求按**去处**分组，写成可执行的一句话。

    分组缺失时归入 :data:`_DEFAULT_GAP_GROUP`（运行期不抛错）——「每个规则名都登记了去处」
    这件事由测试钉住，资格在 CI 里生效；这里只保证**一句需求不会打断整条解析**。
    """
    grouped: dict[str, list[str]] = {}
    for name in names:
        grouped.setdefault(_DEMAND_GAP_GROUPS.get(name, _DEFAULT_GAP_GROUP), []).append(name)
    return tuple(
        f"{_DEMAND_GAP_ADVICE[group]}：{'、'.join(grouped[group])}"
        for group in ("post", "compare", "interaction")
        if group in grouped
    )


def draft_canvas_task(url: str, intent: str, description: str) -> QuickTaskDraft:
    """Parse the goal without replacing the URL or intent chosen on the canvas."""
    return _apply_request_semantics(draft_quick_task(url, intent), description)


def _apply_request_semantics(
    task: QuickTaskDraft, request: str, *, extra_decisions: Sequence[str] = ()
) -> QuickTaskDraft:
    """把需求里的语义接到 ``task`` 上，并**如实声明做不到的**（走查 R3.3 / R4.1 / R5.1）。

    这是确定性解析与 AI 增强解析**共用的一处实现** —— 两个入口各写一份必然漂移，而实测
    正是如此：旧实现里字段清单、「按价格从低到高排序」、「统计每个用户的帖子数」、
    「点击年份 2015 等待 AJAX」全部静默丢失且 ``warnings`` 为空。

    **两条不变量**（缺一条就会落到同一个坑里）：
    1. 凡进入 ``unsupported`` 的名称，都能在 ``warnings`` 里找到对应**去处**；
    2. 凡**已有对等能力**的（R5.1 起含排序/分组/聚合统计），**不得**进入 ``unsupported``
       —— 那是"把既有能力说成没有"，与第 1 条同样是在传递错误信息。
    """
    decisions = [*task.decisions, *extra_decisions]
    warnings = list(task.warnings)

    fields = _extract_requested_fields(request)
    post_processing = _extract_post_processing(request)
    dedup_requests = _extract_dedup_keys(request)
    interactions = _extract_interaction_demands(request)
    requested_formats = _extract_output_formats(request)
    page_count = _extract_page_count(request)
    # 交互在当前自动路径下不会发生 ⇒ 一律如实进 unsupported，并给出去处。
    # 后处理要**分岔**：已有对等能力的给命令（不进 unsupported），其余如实进 unsupported。
    routed = [(name, _POST_PROCESSING_ROUTES[name]) for name in post_processing if name in _POST_PROCESSING_ROUTES]
    unsupported = (
        *(name for name in post_processing if name not in _POST_PROCESSING_ROUTES),
        *interactions,
    )
    if routed:
        warnings.append(
            "以下后处理已有对等能力，可在导出数据后直接运行："
            + "；".join(f"{name} → {route}" for name, route in routed)
        )

    if fields:
        decisions.append("已从需求中读出字段清单：" + "、".join(fields))
    dedup = tuple(name for name in dedup_requests if name in fields)
    unknown_dedup = tuple(name for name in dedup_requests if name not in fields)
    if dedup:
        decisions.append("按需求设置去重键：" + "、".join(dedup))
    if unknown_dedup:
        warnings.append(
            "需求中的去重键不在字段清单内，尚未启用：" + "、".join(unknown_dedup)
        )
    if page_count and page_count != task.max_pages:
        # 既有决策行里写死了默认页数（"最多处理 30 页"）—— 页数被需求改写后必须同步，
        # 否则确认单自相矛盾（决策说 30、访问范围说 50）。
        default_phrase = f"最多处理 {task.max_pages} 页"
        decisions = [
            line.replace(default_phrase, f"最多处理 {page_count} 页") if default_phrase in line else line
            for line in decisions
        ]
        decisions.append(f"页数取自需求：{page_count} 页")
    if requested_formats:
        decisions.append("按需求收窄输出格式：" + "、".join(requested_formats))
    warnings.extend(_demand_gap_warnings(unsupported))

    return replace(
        task,
        max_pages=page_count or task.max_pages,
        output_formats=requested_formats or task.output_formats,
        fields=fields,
        multi_value_fields=tuple(name for name in fields if re.search(rf"(?:全部|所有)\s*{re.escape(name)}", request)),
        post_processing=post_processing,
        deduplicate_by=dedup or task.deduplicate_by,
        unsupported=unsupported,
        decisions=tuple(decisions),
        warnings=tuple(warnings),
    )


def _apply_config_patch(
    task: QuickTaskDraft, patch: dict[str, Any]
) -> tuple[QuickTaskDraft, tuple[str, ...]]:
    """把 AI 建议的 ``config_patch`` 接进草稿（走查 R4.4 路线 B）。

    契约与承载位的对齐表在 ``services/ai_task_designer.py``（``CONFIG_PATCH_ROUTED`` /
    ``CONFIG_PATCH_SECURITY_ONLY`` / ``CONFIG_PATCH_WITHDRAWN``）—— **那里是唯一真源**，
    本函数只负责"接"，不决定接哪些键。

    两件事**不许静默**（与 R1/R2 同一条原则）：

    1. **撤回的键**（产品接不住）若仍被返回 ⇒ 如实告警并给出**真实**的手动去处。
       ★ 措辞是「未应用到任务设置」，**不是**「产品做不到」：配置层确实有
       ``download.extensions`` / ``topic.include_any``，写成"做不到"就是假话。
    2. **取值不合法**（intent 不在白名单、页数越界、类型不对）⇒ 汇总成**一条**告警 ——
       既不逐项刷屏，也不假装没看见。

    Returns:
        ``(接上后的草稿, 需要追加到 warnings 的提醒)``。
    """
    from .ai_task_designer import CONFIG_PATCH_WITHDRAWN

    if not patch:
        return task, ()

    warnings: list[str] = []
    invalid: list[str] = []

    # 1) intent 变了 ⇒ 按新意图**重算默认值**：否则会出现"意图是栏目、页数还是 1"这类错配
    #    （`draft_quick_task` 是纯函数，重跑不会碰网络）。
    patched_intent = patch.get("task_intent")
    if patched_intent is not None:
        if isinstance(patched_intent, str) and patched_intent in QUICK_INTENTS:
            if patched_intent != task.intent:
                task = draft_quick_task(task.url, patched_intent)
        else:
            invalid.append(f"task_intent={patched_intent!r}")

    updates: dict[str, Any] = {}

    source_kind = patch.get("source_kind")
    if source_kind is not None:
        if isinstance(source_kind, str) and source_kind in SOURCE_KINDS:
            updates["source_kind"] = source_kind
        else:
            invalid.append(f"source_kind={source_kind!r}")

    max_pages = patch.get("max_pages")
    if max_pages is not None:
        # bool 是 int 的子类，`True` 不能被当成"1 页"
        if (
            isinstance(max_pages, int)
            and not isinstance(max_pages, bool)
            and MIN_TASK_PAGES <= max_pages <= MAX_TASK_PAGES
        ):
            updates["max_pages"] = max_pages
        else:
            invalid.append(f"max_pages={max_pages!r}")

    for patch_key, carrier in (
        ("process_pdf", "process_pdf"),
        ("monitor_same_url", "monitor_changes"),
    ):
        value = patch.get(patch_key)
        if value is None:
            continue
        if isinstance(value, bool):
            updates[carrier] = value
        else:
            invalid.append(f"{patch_key}={value!r}")

    formats = patch.get("output_formats")
    if formats is not None:
        cleaned = (
            tuple(item.strip() for item in formats if isinstance(item, str) and item.strip())
            if isinstance(formats, (list, tuple))
            else ()
        )
        if cleaned:
            updates["output_formats"] = cleaned
        else:
            invalid.append(f"output_formats={formats!r}")

    if updates:
        task = replace(task, **updates)

    for key, destination in CONFIG_PATCH_WITHDRAWN.items():
        if key in patch:
            warnings.append(f"AI 给出的「{key}」建议未应用到任务设置 —— {destination}")

    if invalid:
        warnings.append("AI 建议中有取值不合法、已忽略的项：" + "、".join(invalid))

    return task, tuple(warnings)


@dataclass(frozen=True, slots=True)
class NaturalLanguageDraft:
    request: str
    task: QuickTaskDraft
    topics: tuple[str, ...]
    schedule: str
    mode: str = "crawl"  # "crawl" | "pdf" | "ambiguous"
    safety_constraints: tuple[str, ...] = (
        "不扩大入口域名", "不写入真实凭据", "不关闭网络安全策略", "不跳过试跑和用户确认"
    )
    file_paths: tuple[str, ...] = ()  # 检测到的文件路径
    ai_enhanced: bool = False
    ai_assumptions: tuple[dict[str, str], ...] = ()
    ai_questions: tuple[dict[str, Any], ...] = ()
    ai_risks: tuple[dict[str, str], ...] = ()
    ai_recommendations: tuple[str, ...] = ()
    budget_exhausted: bool = False
    answered_questions: tuple[dict[str, Any], ...] = ()


def compile_natural_language(request: str, *, fallback_url: str = "") -> NaturalLanguageDraft:
    """三层判定解析自然语言需求。

    ① URL 匹配 → 爬虫模式
    ② 文件路径/扩展名匹配 → PDF 模式
    ③ 都没命中 → 返回 ambiguous 模式，由调用方弹出二选一对话框
    """
    match = _URL.search(request)
    url = match.group(0) if match else fallback_url.strip()
    # ★ 2026-11-26：裸域名补上协议。下游 `auto-analyze` / `run` 都要求真实 URL，
    #   而「抓取 books.toscrape.com 的书名」是清单与对话里最常见的写法。
    #   只补 scheme，不动主机与路径 —— 是否可访问由抓取期决定，不在这里猜。
    if url and "://" not in url:
        url = "https://" + url.lstrip("/")

    # Layer 2: 检测文件路径
    file_paths: list[str] = []
    for m in _FILE_EXT.finditer(request):
        file_paths.append(m.group(1))
    for m in _FILE_PATH.finditer(request):
        fp = m.group(1)
        if fp not in file_paths and not _URL.match(fp):
            file_paths.append(fp)

    has_file = bool(file_paths)
    has_url = bool(url)

    # Layer 3: 都没命中 → ambiguous，由调用方处理
    if not has_url and not has_file:
        # 尝试用 fallback_url 作为保底
        if fallback_url.strip():
            url = fallback_url.strip()
        else:
            # ★ 2026-11-26：这里原来**静默**返回一个指向 `file:///placeholder` 的草稿，
            #   `warnings` 为空。CLI 上那是一条看起来成功的 JSON，用户以为任务配好了。
            #   现在把"缺什么、怎么补"写进 warnings，并明确它还不能直接跑。
            missing = draft_quick_task("file:///placeholder", "save_page")
            # Still a draft that cannot run without a URL, but do not silently drop the
            # fields, output formats, post-processing or warnings the user asked for.
            missing = _apply_request_semantics(missing, request)
            missing = replace(
                missing,
                warnings=(
                    "需求里没有找到网址：请在需求中写清入口地址（如「抓取 https://example.com 的标题」）。"
                    "当前确认单里的地址是占位符，**不能直接运行**；请补上真实 URL 后再生成配置。",
                    *missing.warnings,
                ),
            )
            return NaturalLanguageDraft(
                request=request.strip(),
                task=missing,
                topics=(),
                schedule="manual",
                mode="ambiguous",
            )

    if has_file and not has_url:
        # 纯文件模式 → PDF
        lowered = request.lower()
        schedule = "manual"
        task = draft_quick_task("file:///placeholder", "download_files")
        decisions = list(task.decisions)
        decisions.append("检测到文件路径，切换为 PDF 处理模式")
        task = replace(task, download_files=True, process_pdf=True, decisions=tuple(decisions))
        quoted = [
            next((group for group in match.groups() if group), "")
            for match in _QUOTED.finditer(request)
        ]
        return NaturalLanguageDraft(
            request=request.strip(),
            task=task,
            topics=tuple(item for item in quoted if item),
            schedule=schedule,
            mode="pdf",
            file_paths=tuple(file_paths),
        )

    # URL 模式 → 爬虫（现有逻辑）
    lowered = request.lower()
    wants_monitor = any(word in lowered for word in ("每周", "每天", "监测", "变化", "更新", "调度", "定期"))
    # ★ 2026-11-26 修正：「下载」是**采集**的日常说法，不是「下载附件」。
    #   实测：「下载 https://books.toscrape.com 全部书籍信息」被解析成
    #   download_files=True + process_pdf=True，确认单上写着
    #   「需求包含附件或 PDF，因此启用文件下载和 PDF 处理」—— 用户没说过这句话，
    #   而且纯文本站点根本没有 PDF 可处理。
    #   判据改成「明确说到附件/文档」：附件、PDF、文档后缀；裸「下载」不再算。
    wants_download = any(word in lowered for word in ("附件", "pdf", ".doc", ".xls", ".ppt", ".zip"))
    wants_section = any(word in lowered for word in ("栏目", "列表", "全部", "所有", "整个", "翻页", "分页")) or (_extract_page_count(request) or 1) > 1
    if wants_section:
        intent = "collect_section"
    elif wants_monitor:
        intent = "monitor_changes"
    elif wants_download:
        intent = "download_files"
    elif any(word in lowered for word in ("保存", "截图", "快照")):
        intent = "save_page"
    else:
        intent = "save_page"

    task = draft_quick_task(url, intent)
    extra_decisions = []
    if wants_download and not task.download_files:
        extra_decisions.append("需求包含附件或 PDF，因此启用文件下载和 PDF 处理")
    if wants_monitor and not task.monitor_changes:
        extra_decisions.append("需求包含周期或变化监测，因此保留同址内容版本")
    if wants_download or wants_monitor:
        task = replace(
            task,
            download_files=task.download_files or wants_download,
            process_pdf=task.process_pdf or wants_download,
            monitor_changes=task.monitor_changes or wants_monitor,
        )
    # 走查 R3.3 / R4.1：字段清单 / 后处理 / 输出格式 / 页数接上，做不到的写进 warnings。
    task = _apply_request_semantics(task, request, extra_decisions=extra_decisions)
    quoted = [
        next((group for group in match.groups() if group), "")
        for match in _QUOTED.finditer(request)
    ]

    if "每周" in request:
        schedule = "weekly"
    elif "每天" in request:
        schedule = "daily"
    elif "每月" in request:
        schedule = "monthly"
    elif any(word in request for word in ("监测", "调度", "定期")):
        schedule = "weekly"
    else:
        schedule = "manual"

    return NaturalLanguageDraft(
        request=request.strip(), task=task, topics=tuple(quoted), schedule=schedule, mode="crawl"
    )


def _question_key(question: Any) -> str:
    if isinstance(question, Mapping):
        return str(question.get("question") or question.get("why") or question.get("id") or "")
    return str(question or "")


def _apply_answers(draft: NaturalLanguageDraft, answers: Mapping[str, str] | None) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
    supplied = {str(key): str(value).strip() for key, value in (answers or {}).items()
                if str(key).strip() and str(value).strip()}
    remaining: list[dict[str, Any]] = []
    answered: list[dict[str, Any]] = list(draft.answered_questions)
    known = {_question_key(item) for item in answered}
    for question in draft.ai_questions:
        key = _question_key(question)
        if key in supplied:
            if key not in known:
                answered.append({"question": key, "answer": supplied[key]})
                known.add(key)
        else:
            remaining.append(question)
    return tuple(remaining), tuple(answered)


def _budget_draft(request: str, previous: NaturalLanguageDraft | None,
                  answers: Mapping[str, str] | None) -> NaturalLanguageDraft:
    """Budget exhaustion keeps the understood draft and answers; no new model call."""
    local = compile_natural_language(request)
    base = previous or local
    if previous is not None and local is not None:
        task = base.task
        updates: dict[str, Any] = {}
        if not task.fields and local.task.fields:
            updates["fields"] = local.task.fields
        if not task.output_formats and local.task.output_formats:
            updates["output_formats"] = local.task.output_formats
        if (not task.url or "placeholder" in task.url) and local.task.url and "placeholder" not in local.task.url:
            updates["url"] = local.task.url
        if updates:
            task = replace(task, **updates)
        task = replace(task, warnings=tuple(dict.fromkeys((*task.warnings, *local.task.warnings))))
        base = replace(base, task=task)
    remaining, answered = _apply_answers(base, answers)
    task = replace(base.task, warnings=tuple(dict.fromkeys((
        *base.task.warnings, "AI 预算已耗尽：已保留理解和已回答内容，未再发起模型请求。",
    ))))
    return replace(base, task=task, ai_questions=remaining, answered_questions=answered,
                   budget_exhausted=True, ai_enhanced=bool(previous is not None and previous.ai_enhanced))


def compile_with_ai(
    request: str,
    provider: Any,  # OpenAICompatibleProvider or similar
    *,
    available_components: str = "",
    mode: str = "simple",
    previous_draft: NaturalLanguageDraft | None = None,
    answers: Mapping[str, str] | None = None,
) -> NaturalLanguageDraft:
    """使用 AI provider 增强自然语言解析（E11：与 docstring 契约对齐）。

    本函数从不返回 None——provider 不可用时由调用方先行判断并回退到
    compile_natural_language（见 home.py 的 _AIEnrichWorker）。

    Raises:
        RuntimeError: AI 调用失败（网络、超时、额度等）。
        AIBudgetExceededError: 预算耗尽时不再抛出；返回保留已回答内容与已有草稿的
        NaturalLanguageDraft（budget_exhausted=True），不会发起后续请求。
        AISafetyViolationError: AI 建议越过安全边界被拦截（ValueError 子类，C25）。
        ValueError: AI 返回结果 Schema 校验不通过。
    """
    from ..core.errors import AIPrivacyBlockedError
    from .ai_providers import FallbackProvider
    from .ai_safety import AIBudgetExceededError, AISafetyViolationError
    from .ai_task_designer import (
        _append_ai_audit,
        ai_task_design_audit,
        build_task_design_messages,
        parse_ai_task_output,
        validate_task_config_safety,
    )

    if not request.strip():
        raise ValueError("需求描述不能为空")

    # B05-019：发送任务设计输入前检查许可，不能用主分支许可代替回退分支。
    consent = ("allow_page_text", "AI 任务设计输入")
    check = None
    if isinstance(provider, FallbackProvider):
        generate = provider.prepare_content_generation(*consent)
    else:
        check = getattr(provider, "check_content_allowed", None)
        if callable(check):
            check(*consent)
        generate = provider.generate

    messages = build_task_design_messages(request, available_components, mode)

    try:
        # A direct provider must still have consent after message construction.
        if callable(check):
            check(*consent)
        # C27：显式要求 JSON 对象输出，降低模型返回 Markdown 围栏的概率
        result = generate(messages, temperature=0.0, response_format={"type": "json_object"})
    except AIPrivacyBlockedError:
        raise
    except AIBudgetExceededError as exc:
        # 预算超限不是瞬时故障；保留已有理解与已回答内容，不把异常丢给调用方。
        _append_ai_audit({
            "provider": str(getattr(provider, "name", "unknown")),
            "model": str(getattr(provider, "model", "")),
            "status": "budget_exceeded",
            "error": str(exc)[:300],
        })
        return _budget_draft(request, previous_draft, answers)
    except Exception as exc:
        _append_ai_audit({
            "provider": str(getattr(provider, "name", "unknown")),
            "model": str(getattr(provider, "model", "")),
            "status": "failed",
            "error": str(exc)[:300],
        })
        raise RuntimeError(f"AI 调用失败：{exc}") from exc

    draft = parse_ai_task_output(result.text, request=request)

    # 安全性校验（C30：按用户入口域名做包含校验，拒绝扩大域名）
    entry_domains = [match.group(0) for match in _URL.finditer(request)]
    violations = validate_task_config_safety(draft.config_patch, allowed_domains=entry_domains)
    if violations:
        _append_ai_audit({
            "provider": str(getattr(provider, "name", "unknown")),
            "model": str(getattr(provider, "model", "")),
            "status": "blocked",
            "violations": violations,
        })
        raise AISafetyViolationError(violations)

    # C32：审计落盘
    _append_ai_audit(ai_task_design_audit(result, draft))

    # 将 AI 输出转换为本地草稿格式
    known = draft.known_requirements
    url = str(known.get("url", ""))
    intent = str(known.get("intent") or known.get("task_intent") or "save_page")
    if not url:
        match = _URL.search(request)
        url = match.group(0) if match else ""

    try:
        task = draft_quick_task(url, intent)
    except ValueError:
        # AI 返回了非法 intent：先保留 url 降级为 save_page；
        # url 本身非法时再用占位地址，不整体作废
        try:
            task = draft_quick_task(url, "save_page")
        except ValueError:
            task = draft_quick_task("https://example.com/", "save_page")

    # 走查 R4.4（路线 B）：AI 建议的 `config_patch` 不再"校验完就丢"—— 能接的键接进草稿，
    # 接不住的键如实进 warnings（含真实的手动去处）。★ 顺序有讲究：patch 先落地，再用
    # **需求原文**覆盖 —— 需求是用户自己的话，优先于 AI 的建议。
    task, patch_warnings = _apply_config_patch(task, draft.config_patch)
    if patch_warnings:
        task = replace(task, warnings=task.warnings + patch_warnings)

    # 走查 R4.1：AI 路径**共用同一处**需求语义接线。否则同一条需求"开不开 AI"会给出
    # 不同的字段 / 后处理 / 不支持清单 —— 旧实现是两条路径都静默丢弃，只接一处则会变成
    # **开了 AI 反而更差**，那比不接更坏。
    task = _apply_request_semantics(task, request)
    remaining_questions, answered_questions = _apply_answers(
        NaturalLanguageDraft(request=request.strip(), task=task, topics=(), schedule="manual",
                             ai_questions=tuple(draft.unresolved_questions),
                             answered_questions=previous_draft.answered_questions if previous_draft else ()),
        answers,
    )

    topics_raw = known.get("topics", [])
    topics_list = topics_raw if isinstance(topics_raw, list) else [topics_raw]
    topics = tuple(item for item in (str(t or "").strip() for t in topics_list) if item)

    return NaturalLanguageDraft(
        request=request.strip(),
        task=task,
        topics=topics,
        schedule=str(known.get("schedule", "manual")),
        ai_enhanced=True,
        ai_assumptions=tuple(
            {"field": a.get("field", ""), "value": str(a.get("value", "")),
             "reason": a.get("reason", ""), "confidence": a.get("confidence", "low")}
            for a in draft.assumptions
        ),
        ai_questions=remaining_questions,
        answered_questions=answered_questions,
        ai_risks=tuple(
            {"risk": r.get("risk", ""), "severity": r.get("severity", "medium"),
             "mitigation": r.get("mitigation", "")}
            for r in draft.risks
        ),
        ai_recommendations=tuple(draft.recommended_actions),
    )
