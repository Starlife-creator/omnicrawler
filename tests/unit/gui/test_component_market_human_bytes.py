"""组件市场体积读数：不得逐步整数截断，也不得四舍五入。

## 为什么要有这个文件

`gui/views/component_market_logic.human_bytes` 显示的是**下载体积**，
用户拿它判断「要下多久 / 磁盘够不够」。旧实现是：

    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
        value = int(value / 1024)      # ← 每轮都截断一次

两处缺陷（实测复现）：

1. **层层截断**：`5_143_223_336`（4.79 GiB）被算成 `4.0 GB`，差 0.8 GB。
   每过一级都先砍掉小数，误差逐级放大。
2. **四舍五入给乐观答案**：`1 GiB - 1` 显示成 `1024.0 MB`，看着像另一个量级。
   本仓对体积读数早有一条纪律（`core/utils.human_bytes`、
   `services/component_install.format_bytes`、`commands/self_update._human_bytes`）：
   **向下取整**。这一份漏了。

单位保留 `KB/MB/GB`（不改成 `KiB`）是有意的：这是下载体积提示，用户会拿它
对着网页上的数字看；但「只换一次算、并且向下取整」必须与另一条纪律一致。
"""

from __future__ import annotations

from omnicrawler.gui.views.component_market_logic import human_bytes

KIB = 1024
MIB = 1024 * KIB
GIB = 1024 * MIB


def test_four_point_seven_nine_gib_does_not_collapse_to_four_gib() -> None:
    """旧实现把 4.79 GiB 算成 4.0 GB —— 这是本轮实测的原始缺陷。"""
    text = human_bytes(5_143_223_336)
    assert text == "4.7 GB", f"4.79 GiB 显示成 {text}"


def test_one_gib_minus_one_does_not_cross_the_unit() -> None:
    assert human_bytes(GIB - 1) == "1023.9 MB", human_bytes(GIB - 1)


def test_one_and_a_half_mib_keeps_its_fraction() -> None:
    """旧实现把 1.5 MiB 截成 1.0 MB。"""
    assert human_bytes(MIB * 3 // 2) == "1.5 MB", human_bytes(MIB * 3 // 2)


def test_output_never_exceeds_the_real_value() -> None:
    """核心不变式：显示值换算回字节后不得超过真实值（否则是乐观读数）。"""
    for size in (MIB - 1, MIB, MIB * 3 // 2, GIB - 1, GIB, 5_143_223_336, 3 * GIB + 7):
        text = human_bytes(size)
        number, unit = text.split()
        scale = {"B": 1, "KB": KIB, "MB": MIB, "GB": GIB}[unit]
        assert float(number) * scale <= size, f"{size} 显示成 {text}，超出真实值"


def test_zero_is_still_reported_as_unknown() -> None:
    """0 表示「市场没给体积」，不是「0 字节」—— 语义保持不变。"""
    assert human_bytes(0) == "未知"
    assert human_bytes(-1) == "未知"


def test_bytes_stay_whole_numbers() -> None:
    """字节级不写小数（`1.0 B` 没有意义）。"""
    assert human_bytes(1) == "1 B"
    assert human_bytes(1023) == "1023 B"

