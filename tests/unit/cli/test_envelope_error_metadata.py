"""`--json` envelope 必须采用异常自带的 `suggestion` / `retryable`。

## 为什么

`core/errors.py` 里每个 `OmniCrawlError` 子类都声明了自己的 `suggestion` 与
`retryable`，例如：

    class ConfigParseError(ValueError, OmniCrawlError):
        suggestion = "配置文件存在语法错误；请检查 YAML 缩进…或运行 omnicrawler validate。"

而 `cli/_json_envelope` 从来不看它，一律按**类名**推断。实测：

|类 | 类声明的 retryable | envelope 推断 |
|---|---|---|
| ConfigParseError | False | **True** |
| SelectorSyntaxError | False | **True** |
| ResponseTooLargeError | False | **True** |
| PolicyBlockedError | False | **True** |
| EgressDisabledError | False | **True** |
| CredentialScopeError | False | **True** |
| AIPrivacyBlockedError | False | **True** |
| ExportError | False | **True** |
| TransientFetchError | True | True |

八个全错（只有 `TransientFetchError` 恰好对上）。而且建议文案也全是
「运行 omnicrawler doctor 诊断环境」—— 对一个 YAML 缩进错误这个建议毫无用处。

★ 同一件事写两遍：写在类里的那份从来没生效，而推断的那份是错的。

## 修法

`_suggest()` 与 `_is_retryable()` 都**优先读异常自带的属性**，
只有它没声明时才回到原来的类名推断。

用 `getattr(exc, "suggestion", None)` 而不是 `isinstance(exc, OmniCrawlError)`：
后者会让 `_json_envelope` 依赖 `core.errors`；前者对任何自带这两个属性的
异常都生效（含第三方插件抛的），也不引入导包顺序问题。

## 守卫

- **逐类对拍**：`core/errors.py` 里每个声明了 `retryable` 的类，
  `_is_retryable()` 必须给出同一个值；
- **逐类对拍**：声明了 `suggestion` 的类，`_suggest()` 必须返回同一句话；
- **反向对照**：**未声明**的普通异常（`RuntimeError` 等）仍按原来的类名规则推断，
  不能因为这次改动而变成「永远 False」或「永远一句话」；
- **反向对照**：`FileNotFoundError` 仍必须是不可重试。
"""

from __future__ import annotations

from omnicrawler.cli._json_envelope import _is_retryable, _suggest
from omnicrawler.core import errors as core_errors


def _declared_error_classes() -> list[type[Exception]]:
    """从 `core.errors` 里取所有定义在**该模块**的异常类。"""
    found = []
    for _name, obj in vars(core_errors).items():
        if not (isinstance(obj, type) and issubclass(obj, Exception)):
            continue
        if obj.__module__ != core_errors.__name__:
            continue
        if not hasattr(obj, "retryable"):
            continue
        found.append(obj)
    return sorted(found, key=lambda cls: cls.__name__)


def test_every_declared_error_class_is_found() -> None:
    """空集合会让下面的对拍恒真 —— 先自证有东西可对。"""
    classes = _declared_error_classes()
    assert len(classes) >= 8, f"只找到 {len(classes)} 个异常类"


def test_retryable_matches_the_class_declaration() -> None:
    """★ 核心：类里声明的 `retryable` 必须生效。"""
    mismatches = []
    for cls in _declared_error_classes():
        try:
            exc = cls("测试")
        except Exception:  # noqa: BLE001 - 构造失败就跳过，不伪造结论
            continue
        if _is_retryable(exc) != cls.retryable:
            mismatches.append((cls.__name__, cls.retryable, _is_retryable(exc)))
    assert not mismatches, f"retryable 不一致：{mismatches}"


def test_suggestion_matches_the_class_declaration() -> None:
    """★ 核心：类里写好的建议文案必须被用上。"""
    mismatches = []
    for cls in _declared_error_classes():
        declared = getattr(cls, "suggestion", None)
        if not isinstance(declared, str) or not declared.strip():
            continue
        try:
            exc = cls("测试")
        except Exception:  # noqa: BLE001
            continue
        if _suggest(exc) != declared.strip():
            mismatches.append((cls.__name__, _suggest(exc)[:40], declared[:40]))
    assert not mismatches, f"suggestion 不一致：{mismatches}"


def test_plain_exception_falls_back_to_type_rules() -> None:
    """★ 反向对照：**未声明**的普通异常仍走原来的类名规则。

    否则这次改动会把所有未声明的异常都变成同一个答案。
    """
    assert _is_retryable(FileNotFoundError("x")) is False
    assert _is_retryable(ValueError("x")) is False
    assert _is_retryable(RuntimeError("x")) is True
    # 且它们不得被当成「已声明」去读属性
    assert "suggestion" not in dir(RuntimeError)
    assert _suggest(FileNotFoundError("x")).startswith("确认路径存在")


def test_custom_exception_with_attributes_is_respected() -> None:
    """★ 反向对照：三方（插件）异常只要自带这两个属性就生效。"""

    class CustomError(Exception):
        retryable = True
        suggestion = "这是插件自己的建议"

    exc = CustomError("x")
    assert _is_retryable(exc) is True
    assert _suggest(exc) == "这是插件自己的建议"
