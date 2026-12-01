"""统一字段说明规范。

所有重要配置项都采用统一说明结构：
1. 这是什么
2. 为什么需要
3. 推荐怎么设置
4. 当前默认值
5. 修改后有什么影响
6. 一个真实例子
7. 常见错误
8. 是否可以稍后修改
"""

from __future__ import annotations

import html
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FieldSpec:
    """统一字段说明。"""
    field_id: str
    label: str                    # 业务化标签（如"同时采集数量（并发数）"）
    what: str                     # 这是什么
    why: str                      # 为什么需要
    recommendation: str           # 推荐怎么设置
    default: str                  # 当前默认值
    impact: str                   # 修改后有什么影响
    example: str                  # 一个真实例子
    common_errors: str            # 常见错误
    can_modify_later: bool = True  # 是否可以稍后修改
    technical_name: str = ""      # 技术名称（可选，用于专业模式）


# ---------------------------------------------------------------------------
# 核心配置字段说明
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 字段 ID → help_registry 条目 ID（**唯一配对表**）
#
# ★ 2026-12-01：本模块原来自带一份完整的 `FIELD_SPECS` 文案，与
#   `help_registry` 是**两套并行的帮助系统**，同一个配置项写了两份措辞。
#   实测后果：`concurrency` 的默认值一边写 2、一边写 4（代码是 4）。
#
#   现在按「真实代码」收敛：**文案唯一真源是 `help_registry`**（GUI 的
#   `HelpTooltip` 读的就是它），本模块只保留「字段 → 帮助条目」的映射与渲染。
#   这样 `field_help_html()` 仍可用、仍转义，但不会再产生第二份会漂移的文案。
#
#   映射表刻意写死而不是按名字猜：help_id 是 **UI 锚点名**，与配置键不同名
#   （`http.timeout` ↔ `http.timeout_seconds`、`processors.pdf` ↔
#   `processors.pdf.enabled`）。猜名字会把两条配错。
# ---------------------------------------------------------------------------
FIELD_HELP_IDS: dict[str, str] = {
    "concurrency": "crawl.concurrency",
    "max_pages": "crawl.max_pages",
    "timeout_seconds": "http.timeout",
    "same_host": "crawl.same_host",
    "process_pdf": "processors.pdf",
    "download_extensions": "download.files",
    "monitor_same_url": "updates.same_url",
    "output_formats": "outputs.formats",
    "source_kind": "source.kind",
}

#: 字段 ID → 配置键（`technical_name`），专业/开发者模式显示用。
FIELD_TECHNICAL_NAMES: dict[str, str] = {
    "concurrency": "crawl.concurrency",
    "max_pages": "crawl.max_pages",
    "timeout_seconds": "http.timeout_seconds",
    "same_host": "crawl.same_host",
    "process_pdf": "processors.pdf.enabled",
    "download_extensions": "download.extensions",
    "monitor_same_url": "monitor.same_url",
    "output_formats": "outputs.formats",
    "source_kind": "source.kind",
}


def _spec_from_help(field_id: str) -> FieldSpec | None:
    """把 `help_registry` 的条目投影成 `FieldSpec`。

    投影而不是复制：文案只存一份。`FieldSpec` 的字段是「渲染所需的最小集」，
    与 `HelpEntry` 的八段一一对应，不新增语义。
    """
    from .help_registry import HELP_ENTRIES

    help_id = FIELD_HELP_IDS.get(field_id)
    if help_id is None:
        return None
    entry = HELP_ENTRIES.get(help_id)
    if entry is None:
        return None
    return FieldSpec(
        field_id=field_id,
        label=entry.title,
        what=entry.what,
        why=entry.why,
        recommendation=entry.how,
        default=entry.default_behavior,
        impact=entry.change_impact,
        example=entry.example,
        common_errors=entry.common_errors,
        can_modify_later=True,
        technical_name=FIELD_TECHNICAL_NAMES.get(field_id, ""),
    )


#: 仅用于**测试注入覆盖**（`monkeypatch.setitem(FIELD_SPECS, ...)`）。
#: 生产读取一律走 `_spec_from_help()` —— 文案真源在 `help_registry`。
FIELD_SPECS: dict[str, FieldSpec] = {}


def get_field_spec(field_id: str) -> FieldSpec | None:
    """获取指定字段的说明（内容来自 `help_registry` 这一唯一真源）。"""
    override = FIELD_SPECS.get(field_id)
    if override is not None:
        return override
    return _spec_from_help(field_id)



def field_help_html(field_id: str, *, mode: str = "simple") -> str:
    """生成字段帮助 HTML。

    简单模式：业务化表达，技术名称放在补充说明。
    专业/开发者模式：同时显示技术名称。
    """
    spec = get_field_spec(field_id)
    if spec is None:
        return f"<p>未找到字段 '{html.escape(field_id)}' 的帮助信息。</p>"

    # B-P2-19：所有插值统一 html.escape；技术名进入 <code> 前同样转义（纵深防御）。
    label = html.escape(spec.label)
    if mode != "simple" and spec.technical_name:
        label = f"{label}（<code>{html.escape(spec.technical_name)}</code>）"

    parts = [
        f"<h3>{label}</h3>",
        "<dl>",
        f"<dt><b>这是什么</b></dt><dd>{html.escape(spec.what)}</dd>",
        f"<dt><b>为什么需要</b></dt><dd>{html.escape(spec.why)}</dd>",
        f"<dt><b>推荐设置</b></dt><dd>{html.escape(spec.recommendation)}</dd>",
        f"<dt><b>当前默认值</b></dt><dd>{html.escape(spec.default)}</dd>",
        f"<dt><b>修改影响</b></dt><dd>{html.escape(spec.impact)}</dd>",
        f"<dt><b>示例</b></dt><dd>{html.escape(spec.example)}</dd>",
        f"<dt><b>常见错误</b></dt><dd>{html.escape(spec.common_errors)}</dd>",
    ]
    if spec.can_modify_later:
        parts.append("<dt><b>可否稍后修改</b></dt><dd>✓ 可以，在运行前均可修改</dd>")
    else:
        parts.append("<dt><b>可否稍后修改</b></dt><dd>✗ 任务开始后不可修改</dd>")
    parts.append("</dl>")

    return "\n".join(parts)


def all_field_ids() -> list[str]:
    """返回所有已注册的字段 ID。"""
    return sorted(FIELD_HELP_IDS)
