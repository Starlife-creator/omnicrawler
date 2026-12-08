"""``browser.kernel_family`` 必须真的决定 launch 哪个引擎（配置键接线守卫）。

## 接线前的状态（两个断点）

````
用户在内核页选 firefox
  → 写 QSettings "browser/kernel_family" = "firefox"     ← 存了
  → emit kernel_selected("firefox")                      ← 发了
  → ……没有任何最终消费者……                                  ← 断了
而真正决定 launch 引擎的 resolve_browser_runtime()
只看 browser.provider_id / browser.engine                  ← 不读 kernel_family
```

⇒ 用户在界面上「换了内核」，**没有任何一次抓取会用它**。

## 判据

``kernel_family`` 接进优先级链之后，必须能真的改变 ``engine_family``：

| 配置 | 期望 engine_family | driver_kind |
|---|---|---|
| ``kernel_family: firefox`` | firefox | playwright |
| ``kernel_family: webkit`` | webkit | playwright |
| ``kernel_family: ""``（auto） | chromium | playwright |
| ``engine: selenium-something`` + 空 family | chromium | selenium |

另有优先级：显式 ``preferred_id`` 必须压过 ``kernel_family``。
"""

from __future__ import annotations

import pytest

from omnicrawler.fetching.browser_launch import resolve_browser_runtime


def _spec(browser: dict[str, object], **kwargs: object):
    config = {"browser": browser, "http": {}}
    return resolve_browser_runtime(config, **kwargs)


@pytest.mark.parametrize(
    ("family", "expected_engine"),
    [("firefox", "firefox"), ("webkit", "webkit"), ("chromium", "chromium")],
)
def test_kernel_family_selects_engine(family: str, expected_engine: str) -> None:
    spec = _spec({"kernel_family": family})
    assert spec.engine_family == expected_engine, (
        f"kernel_family={family!r} 未生效：engine_family={spec.engine_family!r}"
    )


def test_empty_kernel_family_is_auto() -> None:
    """空串必须保持既有行为（auto → chromium/playwright）。"""
    spec = _spec({"kernel_family": ""})
    assert spec.engine_family == "chromium"
    assert spec.driver_kind == "playwright"


def test_engine_still_works_when_family_empty() -> None:
    """反向保护：不配 family 时 ``engine`` 仍决定 driver（既有行为不回归）。"""
    spec = _spec({"kernel_family": "", "engine": "selenium"})
    assert spec.driver_kind == "selenium"
    assert spec.engine_family == "chromium"


def test_explicit_preferred_id_beats_kernel_family() -> None:
    """优先级：显式 preferred_id > kernel_family。"""
    spec = _spec({"kernel_family": "webkit"}, preferred_id="firefox")
    assert spec.engine_family == "firefox", spec.engine_family


def test_kernel_family_does_not_change_driver_kind_by_accident() -> None:
    """``kernel_family`` 是**引擎族**，不该把 playwright 变成 selenium。"""
    spec = _spec({"kernel_family": "firefox", "engine": "playwright"})
    assert spec.engine_family == "firefox"
    assert spec.driver_kind == "playwright"


def test_provider_overrides_family_without_losing_selenium_driver() -> None:
    spec = _spec({"engine": "playwright", "provider_id": "selenium-firefox", "kernel_family": "chromium"})
    assert (spec.driver_kind, spec.engine_family) == ("selenium", "firefox")
    legacy = _spec({"engine": "selenium", "kernel_family": "firefox"})
    assert (legacy.driver_kind, legacy.engine_family) == ("selenium", "firefox")


def test_family_override_cannot_inherit_another_providers_binary() -> None:
    spec = _spec({"provider_id": "playwright", "executable_path": "old-chrome", "channel": "chrome"},
                 preferred_id="playwright-firefox")
    assert spec.executable_path is None and spec.channel is None


def test_custom_local_firefox_requires_path_and_preserves_family() -> None:
    import pytest

    with pytest.raises(ValueError, match="executable_path"):
        _spec({"provider_id": "system-browser", "kernel_family": "firefox"})
    spec = _spec({"provider_id": "system-browser", "kernel_family": "firefox", "executable_path": "local-ff"})
    assert (spec.driver_kind, spec.engine_family, spec.executable_path) == ("playwright", "firefox", "local-ff")


def test_explicit_provider_does_not_hide_invalid_configured_engine() -> None:
    import pytest

    with pytest.raises(ValueError, match=r"browser\.engine"):
        _spec({"engine": "unknown", "provider_id": "selenium-firefox"})
