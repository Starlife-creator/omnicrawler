"""A-1：GUI 校验器 JSONPath 语法级校验测试。

validate_selector_format 对 jsonpath 类型从「仅 $ 前缀」升级为
core/jsonpath.compile_path 严格语法校验（与在线验证引擎一致）。
"""

from __future__ import annotations

from omnicrawler.gui.core.config_model import FieldDef
from omnicrawler.gui.core.validator import validate_selector_format


def _field(selector: str) -> FieldDef:
    return FieldDef(name="title", selector=selector, selector_type="jsonpath")


def test_jsonpath_valid_syntax_passes() -> None:
    assert validate_selector_format(_field("$.data.items[*].title")) == []


def test_jsonpath_rejects_unsupported_recursive_syntax() -> None:
    errors = validate_selector_format(_field("$.data..title"))
    assert any("语法错误" in item and "递归搜索" in item for item in errors)


def test_jsonpath_rejects_unclosed_bracket() -> None:
    errors = validate_selector_format(_field("$.data.items[0"))
    assert any("语法错误" in item for item in errors)


def test_bare_key_jsonpath_is_accepted_like_the_engine() -> None:
    """★ 裸 key 必须与引擎一致地放行（2026-12-11 订正）。

    此前这里断言「必须以 $ 开头」，但引擎 `json_path()` 与配置校验**都接受**
    裸 key（`sources/site_adapters.py` 内部就写 `links.next.href`）。
    GUI 单方面要求 `$` 会把一条能正常跑通的路径判成非法 ——
    这正是 `core/jsonpath.py` 与 `jsonpath_unsupported` 那组用例在防的分裂。
    现在判据统一交给 `compile_path`：它能接受什么，GUI 就接受什么。
    """
    assert validate_selector_format(_field("data.items[*]")) == []
    assert validate_selector_format(_field("links.next.href")) == []


def test_dollar_prefixed_form_still_works() -> None:
    """带 `$` 的写法当然也继续有效（不能为了放行裸 key 误伤标准写法）。"""
    assert validate_selector_format(_field("$.items[*]")) == []


def test_jsonpath_accepts_quoted_key_and_slice_like_the_engine() -> None:
    """★ 与引擎同口径：引号键 / 切片现在**都合法**，GUI 不能再拦。

    此用例原先断言这两类写法必须报错（那时引擎也还不支持）。实现落地后
    改为放行 —— 判据仍统一交给 `compile_path`，GUI 不另写一套。
    """
    assert validate_selector_format(_field("$['data'].items")) == []
    assert validate_selector_format(_field('$.data["items"]')) == []
    assert validate_selector_format(_field("$.items[1:3]")) == []
    assert validate_selector_format(_field("$.items[::2]")) == []

# ── 维护者审查（2026-12-12）：放行裸 key 之后补回类型错配信号 ──────


def test_xpath_shaped_selector_flagged_when_type_is_jsonpath() -> None:
    errors = validate_selector_format(_field("//div[@id='main']"))
    assert any("XPath" in item for item in errors)


def test_css_shaped_selector_flagged_when_type_is_jsonpath() -> None:
    assert any("CSS" in item for item in validate_selector_format(_field("#main")))
    assert any("CSS" in item for item in validate_selector_format(_field("div > a")))


def test_quoted_key_containing_css_or_xpath_shapes_is_not_flagged() -> None:
    """★ 反方向：引号键里出现 `//` / `#` / ` > ` 是合法字面量。"""
    assert validate_selector_format(_field("$['a > b']")) == []
    assert validate_selector_format(_field("$['#hash']")) == []
    assert validate_selector_format(_field("$['//x']")) == []


def test_bare_key_still_passes_the_cross_check() -> None:
    assert validate_selector_format(_field("links.next.href")) == []

