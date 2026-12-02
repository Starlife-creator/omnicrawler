"""`omnicrawler status` 的文本渲染：不许出现「空标签」行。

## 为什么要有这个文件

`_print_text` 里最后一段旧实现是：

    print(f"   配置:    {result.get('config_path', '')}")

它**无条件**执行。但 `config_path` 并非总有值：

* `execute()` 在「数据库不存在」分支返回 `{"crawl": {"status": "not_started", ...}}`，
  该分支**不带** `config_path`（见同文件 16-17 行）—— 文本模式照样会走到最后一行；
* 别的调用方（GUI / 测试 / 将来的 SDK）也可以不带这个键。

于是用户会看到一行尾部空白的「配置:」—— 看起来像某个值丢了，
而实际上「没有配置路径」本身就是完整信息。

判据：**只有真的有值才打这一行**。
"""

from __future__ import annotations

import contextlib
import io

from omnicrawler.commands import run_status


def _render(payload: dict) -> str:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        run_status._print_text(payload)
    return buffer.getvalue()


def test_no_empty_config_line_when_key_is_absent() -> None:
    """没有 config_path 时不得出现空的「配置:」行。"""
    out = _render({"crawl": {"latest_run": {}, "totals": {}}, "pdf": {}})
    for line in out.splitlines():
        if line.strip().startswith("配置"):
            raise AssertionError(f"出现空标签行：{line!r}")


def test_empty_string_is_treated_as_absent() -> None:
    """空串与缺键同义 —— 打印一个空格什么都不说明。"""
    out = _render({"crawl": {}, "pdf": {}, "config_path": ""})
    assert "配置" not in out


def test_real_config_path_is_printed() -> None:
    """反向对照：真有路径时必须打出来（否则这是把功能删掉而不是修好）。"""
    out = _render({"crawl": {}, "pdf": {}, "config_path": "/tmp/project.yaml"})
    assert "/tmp/project.yaml" in out
    assert "配置" in out
