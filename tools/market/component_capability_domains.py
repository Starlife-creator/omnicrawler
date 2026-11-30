# SPDX-License-Identifier: MIT
"""组件能力域的**单一真源**：`ocr.` 是保留前缀，只有真 OCR 引擎能声明。

## 为什么要有这个模块

`ocr.` 这个判断此前在**三处各写一份**：

| 位置 | 用途 |
|---|---|
| `tools/gates/check_component_capability_domains.py` | 主仓门禁（查产物） |
| `tools/market/new_component.py` | 脚手架前置校验（查输入） |
| `OmniCrawler-market/tools/check_component_recipes.py` | 市场发布门禁（跨仓副本） |

三份手工同步，必然漂移 —— 本仓已经因为「同一判据写两遍」踩过多次
（i18n 覆盖率、权限白名单、schema 派生白名单）。**新增一份就多一个漂移点。**

## 跨仓那份为什么不 import 这里

市场仓 CI 只 checkout 市场仓，**不能** import 主仓代码（那是刻意的隔离）。
所以市场仓保留内联副本是**设计如此**，由
`tools/gates/check_cross_repo_copies.py` 的结构比对守着不漂移。

本模块负责**主仓内部**的两处（门禁 + 脚手架）不再各写一份。

## 边界

本模块只提供**数据与谓词**，不做 IO、不进口任何重依赖 ——
这样门禁（零网络、毫秒级）与脚手架都能安全 import。
"""
from __future__ import annotations

#: 真 OCR 引擎的组件 id。
#:
#: 判定依据：这些组件的 `entry.engine` 是真正的 OCR 推理后端
#: （paddle / rapidocr / easyocr / doctr / tesseract），其余组件
#: 即使做图像相关处理（缩略图、裁剪）也不得占用 `ocr.` 域名。
OCR_COMPONENT_IDS = frozenset({
    "ocr-paddle",
    "ocr-rapidocr",
    "ocr-easyocr",
    "ocr-doctr",
    "tesseract-chi-sim",
})

#: 保留的能力名前缀。命中它就必须是上面那个集合里的组件。
RESERVED_CAPABILITY_PREFIX = "ocr."


def is_ocr_engine(component_id: str) -> bool:
    """该组件是否是真 OCR 引擎（可以声明 `ocr.*`）。"""
    return component_id in OCR_COMPONENT_IDS


def is_reserved_capability(capability: str) -> bool:
    """该能力名是否落在保留前缀下。"""
    return capability.strip().lower().startswith(RESERVED_CAPABILITY_PREFIX)


def violation(component_id: str, capability: str) -> str | None:
    """若这条声明违规，返回说明文字；否则 None。

    判据：命中保留前缀、且组件不是真 OCR 引擎。
    """
    if not is_reserved_capability(capability):
        return None
    if is_ocr_engine(component_id):
        return None
    return (
        f"{component_id}: 声明了 {capability.strip().lower()!r} 但不是 OCR 引擎组件；"
        f"`{RESERVED_CAPABILITY_PREFIX}` 是保留前缀，只给真 OCR 引擎 —— "
        "否则它会和 OCR 引擎抢同一个能力槽位（CI 上真实发生过）"
    )


__all__ = [
    "OCR_COMPONENT_IDS",
    "RESERVED_CAPABILITY_PREFIX",
    "is_ocr_engine",
    "is_reserved_capability",
    "violation",
]
