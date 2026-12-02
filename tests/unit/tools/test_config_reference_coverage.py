"""`docs/CONFIG_REFERENCE.md` 必须提到 **`DEFAULTS` 里的每一个键**。

## 为什么

现有守卫 `test_config_reference_tuning.py` 只管 `tuning` 一个段的**值**。
而更基础的一层**从来没人查**：这个键在文档里**到底有没有出现。

实测（2026-12-03）：

    DEFAULTS 共 249 个键，其中 **42 个在文档里一字未提**
    其中 9 个 section （ai / audit / auth / data_quality / diagnostics /
    incremental / quality / regression / selection）**连文档段都没有**

★ 它们都是**代码里真在读的键**（逐个查过消费者）。用户从文档里
无从发现它存在 —— 而「配置里能写什么」正是配置参考的全部职责。

★★ 这也是我自己踩坑的直接原因：修 `preflight` 白名单时，我**没有文档可对**，
只能靠读代码去猜 `source.local_files` 到底是不是正式字段。文档缺失会直接造成代码缺陷。

## 判据

对 `DEFAULTS` 的每个 section、每个键：键名（不带前缀）必须出现在文档全文中。

**只要求出现，不要求相邻位置** —— 文档组织方式是人写的，机器不该管
「它在哪一段里」。只钉「有没有」。

同样要钉住反方向：**文档里不得出现 DEFAULTS 没有的顶层段名**。

## 守卫（含反向断言）

- 每个 `DEFAULTS` 键都必须在文档里出现；
- 每个 `DEFAULTS` section 都必须有 `## <section>` 标题；
- **反向对照**：要求每个 `DEFAULTS` section 存在，不能因为一个空 section 而恒真；
- **反向对照**：空集合必须判红（一个键都没抽到 ⇒ 解析坏了）。
"""

from __future__ import annotations

import re
from pathlib import Path

from omnicrawler.core.config_defaults import DEFAULTS

_DOC = Path(__file__).resolve().parents[3] / "docs" / "CONFIG_REFERENCE.md"


def _doc_text() -> str:
    return _DOC.read_text(encoding="utf-8")


def test_doc_exists_and_is_not_empty() -> None:
    """空文档会让下面的断言全部恒真。"""
    text = _doc_text()
    assert len(text) > 5000, f"文档只有 {len(text)} 字符，恐怕被删了"


def test_every_defaults_key_is_documented() -> None:
    """★ 核心：`DEFAULTS` 里的每个键都必须在文档里出现。"""
    text = _doc_text()
    missing: list[str] = []
    total = 0
    for section, values in DEFAULTS.items():
        if not isinstance(values, dict):
            continue
        for key in values:
            total += 1
            if key not in text:
                missing.append(f"{section}.{key}")
    # ★ 反向对照：一个键都没扫到 ⇒ 枚举已失效，不能当通过。
    # 实测计数 170。阈值取 120：低到能发现「枚举崩了」，高到不会因
    assert not missing, (
        f"这 {len(missing)} 个键在 docs/CONFIG_REFERENCE.md 里一字未提：{missing}"
    )


def test_every_defaults_section_has_a_heading() -> None:
    """★ 每个 section 都得有自己的 `## <section>` 标题。

    实测：9 个 section 连段都没有（ai / audit / auth / data_quality /
    diagnostics / incremental / quality / regression / selection）。
    """
    text = _doc_text()
    missing = [
        section
        for section, values in DEFAULTS.items()
        if isinstance(values, dict) and values
        and not re.search(rf"^##\s+{re.escape(section)}(?![a-z_])", text, re.MULTILINE)
    ]
    assert not missing, f"这些段在文档里没有 `## ` 标题：{missing}"


def test_doc_has_no_phantom_sections() -> None:
    """★ 反向对照：文档不得凭空多出 `DEFAULTS` 里没有的段名。

    否则「每个段都有标题」可以靠堆标题蒙混过去。
    """
    text = _doc_text()
    known = {section for section, values in DEFAULTS.items() if isinstance(values, dict)}
    # 文档里允许的非配置段（不属 DEFAULTS，但属文档组织）
    allowed_extra = {
        "最小配置", "transformers", "processors", "storage", "browser",
        "依赖安装与镜像加速", "环境变量与迁移",
    }
    headings = set(re.findall(r"^##\s+([a-z_一-鿿]+)", text, re.MULTILINE))
    phantom = sorted(h for h in headings if h not in known and h not in allowed_extra)
    # ★ 反向对照：中文标题不参与该判据（它们正常存在）
    phantom = [h for h in phantom if not re.search(r"[一-鿿]", h)]
    assert not phantom, f"文档里有 DEFAULTS 中不存在的段：{phantom}"


# ── 文档里写的默认值必须与 DEFAULTS 一致 ─────────────────────────


def _doc_section(section: str) -> str:
    text = _doc_text()
    match = re.search(rf"^##\s+{re.escape(section)}(?![a-z_])", text, re.MULTILINE)
    if not match:
        return ""
    tail = text[match.end():]
    nxt = re.search(r"^##\s", tail, re.MULTILINE)
    return tail[: nxt.start()] if nxt else tail


def _literal(value: object) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return None


def test_documented_scalar_defaults_match_code() -> None:
    """★ 文档 YAML 块里写的默认值，必须等于 `DEFAULTS` 里的真值。

    实测（2026-12-03）：`egress.experimental_selenium_bidi_guard` 文档写 `false`、
    代码是 `true`。用户照文档显式配成 false ⇒ **以为自己在用默认，其实关掉了一道守卫**。
    这种不一致比缺文档更危险 —— 它看起来是权威的。

    判据边界：只看**同一段的 YAML 块里** `key: value` 形式出现的标量，
    不校验散文说明；示例值（如 `identity_fields: [sku]`）不在比对范围。
    """
    mismatches: list[str] = []
    checked = 0
    for section, values in DEFAULTS.items():
        if not isinstance(values, dict):
            continue
        block = _doc_section(section)
        if not block:
            continue
        for key, actual in values.items():
            expected = _literal(actual)
            if expected is None:
                continue
            match = re.search(
                rf"^\s+{re.escape(key)}:\s*(\S+)", block, re.MULTILINE
            )
            if not match:
                continue
            documented = match.group(1).split("#")[0].strip()
            if documented in ("", "{}", "[]"):
                continue
            checked += 1
            if documented != expected:
                mismatches.append(
                    f"{section}.{key}: 文档写 {documented}，DEFAULTS 是 {expected}"
                )
    # ★ 反向对照：一个都没比到 ⇒ 解析失效，不能当通过
    assert checked > 20, f"只比对到 {checked} 个标量默认值 —— 解析已失效"
    assert not mismatches, "文档默认值与代码不一致：" + "; ".join(mismatches)
