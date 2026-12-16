from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.fetching import session_crypto
from omnicrawler.fetching.browser_fetcher import BrowserFetcher, PlaywrightPool
from omnicrawler.security.policy import NetworkTargetPolicy


def _config(tmp_path: Path, *, persist=False, capture_limit=1024):
    value = {
        "project": {"name": "browser-test", "workspace": str(tmp_path / "workspace")},
        "source": {"kind": "browser", "seeds": ["https://example.org"]},
        "http": {
            "resolve_dns": False,
            "respect_robots": False,
            "delay_seconds": 0,
            "headers": {"X-Global": "yes"},
        },
        "browser": {
            "engine": "playwright",
            "headless": True,
            "capture_api_responses": True,
            "max_api_response_bytes": capture_limit,
            "max_api_capture_bytes": capture_limit * 2,
        },
        "session": {"persist_cookies": persist, "name": "account"},
    }
    path = tmp_path / "browser.yaml"
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    return load_config(path)


SCROLL_POSITION_SCRIPT = (
    "const before=window.scrollY;"
    "window.scrollTo(0,document.documentElement.scrollHeight);"
    "return window.scrollY>before;"
)
PLAYWRIGHT_SCROLL_POSITION_SCRIPT = f"(()=>{{{SCROLL_POSITION_SCRIPT}}})()"


class _Locator:
    def __init__(self, count=1):
        self._count = count
        self.calls = []

    def count(self):
        return self._count

    def and_(self, other):
        self.calls.append(("intersection", other))
        return self

    @property
    def first(self):
        self.calls.append(("first", None))
        return self

    def wait_for(self, **kwargs):
        self.calls.append(("wait_for", kwargs))

    def click(self, **kwargs):
        self.calls.append(("click", kwargs))

    def fill(self, value):
        self.calls.append(("fill", value))

    def press(self, value):
        self.calls.append(("press", value))

    def select_option(self, value):
        self.calls.append(("select_option", value))

    def check(self):
        self.calls.append(("check", None))


class _Page:
    def __init__(self):
        self.locators = {"#ok": _Locator(), "#missing": _Locator(0), "#fallback": _Locator()}
        self.calls = []

    def locator(self, selector):
        return self.locators.setdefault(selector, _Locator(0))

    def get_by_role(self, role, name=None):
        self.calls.append(("role", role, name))
        return self.locators["#ok"]

    def wait_for_url(self, value, timeout):
        self.calls.append(("wait_for_url", value, timeout))

    def evaluate(self, script):
        self.calls.append(("evaluate", script))
        return getattr(self, "scroll_position", 0)

    def wait_for_timeout(self, value):
        self.calls.append(("wait_for_timeout", value))


def test_playwright_action_contract_all_actions_optional_and_errors() -> None:
    page = _Page()
    actions = [
        {"action": "wait_for", "selector": "#ok", "timeout_ms": 20},
        {"action": "wait_for_url", "value": "**/done", "timeout_ms": 30},
        {"action": "click", "selectors": ["#missing", "#fallback"]},
        {"action": "fill", "role": "textbox", "name": "Search", "value": "policy"},
        {"action": "press", "selector": "#ok", "key": "Enter"},
        {"action": "select_option", "selector": "#ok", "value": "two"},
        {"action": "check", "selector": "#ok"},
        {"action": "scroll_bottom", "times": 2, "pause_ms": 0},
        {"action": "wait_ms", "value": 12},
        {"action": "manual_pause", "timeout_ms": 13},
        {"action": "click", "selector": "#missing", "if_present": True},
        {"action": "unknown", "optional": True},
    ]
    BrowserFetcher._run_actions(page, actions)
    assert ("intersection", page.locators[":visible"]) in page.locators["#ok"].calls
    assert ("wait_for", {"state": "visible", "timeout": 20}) in page.locators["#ok"].calls
    assert ("click", {"timeout": 10000}) in page.locators["#fallback"].calls
    assert ("fill", "policy") in page.locators["#ok"].calls
    assert len([item for item in page.calls if item[0] == "evaluate"]) == 4
    assert ("wait_for_timeout", 12) in page.calls
    assert ("wait_for_timeout", 13) in page.calls

    assert BrowserFetcher._action_locator(page, {"selectors": ["#missing", "#fallback"]}) is page.locators["#fallback"]
    assert BrowserFetcher._action_locator(page, {}) is None
    with pytest.raises(RuntimeError, match="第 1 步"):
        BrowserFetcher._run_actions(page, [{"action": "click"}])
    with pytest.raises(RuntimeError, match="不支持"):
        BrowserFetcher._run_actions(page, [{"action": "unknown"}])


class _Element:
    def __init__(self, name="Target", selected=False):
        self.accessible_name = name
        self.text = name
        self.selected = selected
        self.calls = []

    def click(self):
        self.calls.append(("click", None))
        self.selected = True

    def clear(self):
        self.calls.append(("clear", None))

    def send_keys(self, value):
        self.calls.append(("send_keys", value))

    def is_displayed(self):
        return True

    def is_selected(self):
        return self.selected


class _Driver:
    def __init__(self):
        self.current_url = "https://example.org/done"
        self.element = _Element()
        self.scripts = []

    def find_elements(self, _by, selector):
        return [] if selector == "#missing" else [self.element]

    def execute_script(self, script):
        self.scripts.append(script)
        return getattr(self, "scroll_position", 0)


def test_selenium_action_contract_all_actions(monkeypatch) -> None:
    support_ui = pytest.importorskip("selenium.webdriver.support.ui")

    class Wait:
        def __init__(self, driver, timeout, *, ignored_exceptions=()):
            self.driver = driver
            self.timeout = timeout

        def until(self, callback):
            value = callback(self.driver)
            if not value:
                raise TimeoutError("condition failed")
            return value

    selected = []

    class Select:
        def __init__(self, element):
            self.element = element

        def select_by_value(self, value):
            selected.append(value)

    monkeypatch.setattr(support_ui, "WebDriverWait", Wait)
    monkeypatch.setattr(support_ui, "Select", Select)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    driver = _Driver()
    BrowserFetcher._run_selenium_actions(
        driver,
        [
            {"action": "wait_for", "selector": "#ok"},
            {"action": "wait_for_url", "value": "**/done"},
            {"action": "click", "selector": "#ok"},
            {"action": "fill", "selector": "#ok", "value": "policy"},
            {"action": "press", "selector": "#ok", "key": "Enter"},
            {"action": "select_option", "selector": "#ok", "value": "two"},
            {"action": "check", "selector": "#ok"},
            {"action": "scroll_bottom", "times": 2, "pause_ms": 1},
            {"action": "wait_ms", "value": 5},
            {"action": "manual_pause", "timeout_ms": 6},
            {"action": "click", "selector": "#missing", "if_present": True},
            {"action": "unknown", "optional": True},
        ],
    )
    assert selected == ["two"]
    assert len(driver.scripts) == 4
    assert ("clear", None) in driver.element.calls
    assert any(call[0] == "send_keys" for call in driver.element.calls)

    with pytest.raises(RuntimeError, match="浏览器动作第 1 步失败"):
        BrowserFetcher._run_selenium_actions(driver, [{"action": "unknown"}])


def test_stalled_playwright_scroll_returns_to_top_before_retry() -> None:
    class StalledPage(_Page):
        def evaluate(self, script):
            self.calls.append(("evaluate", script))
            return False if "return" in script else None

    page = StalledPage()
    BrowserFetcher._run_actions(page, [{"action": "scroll_bottom", "times": 2, "pause_ms": 0}])
    assert [script for name, script in page.calls if name == "evaluate"] == [
        PLAYWRIGHT_SCROLL_POSITION_SCRIPT,
        "window.scrollTo(0,0)",
        PLAYWRIGHT_SCROLL_POSITION_SCRIPT,
        "window.scrollTo(0,0)",
    ]


class _StalledDriver(_Driver):
    def execute_script(self, script):
        self.scripts.append(script)
        return False


def test_stalled_selenium_scroll_returns_to_top_before_retry() -> None:
    driver = _StalledDriver()
    BrowserFetcher._run_selenium_actions(driver, [{"action": "scroll_bottom", "times": 2, "pause_ms": 0}])
    assert driver.scripts == [
        SCROLL_POSITION_SCRIPT,
        "window.scrollTo(0,0)",
        SCROLL_POSITION_SCRIPT,
        "window.scrollTo(0,0)",
    ]


def test_scroll_does_not_import_optional_selenium_package() -> None:
    driver = _StalledDriver()
    with patch.dict("sys.modules", {"selenium": None}):
        BrowserFetcher._run_selenium_actions(driver, [{"action": "scroll_bottom", "times": 1}])
    assert driver.scripts == [SCROLL_POSITION_SCRIPT, "window.scrollTo(0,0)"]


class _Context:
    def __init__(self):
        self.headers = None
        self.storage_path = None
        self.closed = False
        # B5：记录注入的 init 脚本（path= 与 script= 两种形态都收）
        self.init_scripts = []

    def add_init_script(self, script=None, *, path=None):
        self.init_scripts.append(path if path is not None else script)

    def set_extra_http_headers(self, headers):
        self.headers = headers

    def storage_state(self, path=None):
        # U5 后 pool 只用**无参**形态（取 dict → 信封封装）；path 形态仅为真实 API 完整性保留。
        if path is not None:
            self.storage_path = Path(path)
            self.storage_path.write_text("{}", encoding="utf-8")
            return None
        self.state_calls = getattr(self, "state_calls", 0) + 1
        return {"cookies": []}

    def close(self):
        self.closed = True


class _Browser:
    def __init__(self):
        self.options = None
        self.context = _Context()

    def new_context(self, **options):
        self.options = options
        return self.context


def _pool(config):
    pool = object.__new__(PlaywrightPool)
    pool.config = config
    pool.target_policy = NetworkTargetPolicy(config)
    return pool


def test_pool_context_state_headers_proxy_and_route_guard(tmp_path: Path) -> None:
    config = _config(tmp_path, persist=True)
    pool = _pool(config)
    request = CrawlRequest(
        "https://example.org",
        headers={"X-Request": "yes"},
        meta={"account": "user/name", "proxy": "http://proxy.example:8080"},
    )
    key = pool._context_key(request)
    assert key == "user/name|http://proxy.example:8080"
    state_path = pool._state_path(key)
    # U1：文件名规则改为「可读账户前缀 + 身份摘要」（session_state.session_name）。
    # 旧规则把整个 `account|proxy` 替换非法字符后当文件名，会把代理里的
    # 用户名口令**字面写进文件名**（旧断言钉的正是那个形态）。这里改为钉住
    # **新规则的安全性质**：账户前缀可读、代理不出现在名字里。
    assert state_path is not None
    assert state_path.name.startswith("user_name-")
    assert "proxy.example" not in state_path.name
    assert state_path.suffixes == [".playwright", ".json"]
    state_path.parent.mkdir(parents=True)
    state_path.write_text("{}", encoding="utf-8")

    browser = _Browser()
    context = pool._new_context(browser, key, request)
    # U5（§11.8）：传入的是**解密后的 dict**（种子为旧明文 ⇒ 读取时迁移为信封），
    # 不再是路径串 —— 明文绝不经 Playwright 的 path 参数二次落盘。
    assert browser.options is not None
    assert browser.options["storage_state"] == {}
    assert session_crypto.classify_snapshot(state_path.read_bytes()) == "envelope"
    assert browser.options["proxy"] == {"server": "http://proxy.example:8080"}
    assert context.headers == {"X-Global": "yes", "X-Request": "yes"}

    with patch("os.chmod", side_effect=OSError("unsupported")):
        pool._save_context(context, key)
    # U5（§11.8）：保存＝无参取 dict → 信封原子写（0600；chmod 失败不致命，secrets_store 同口径）。
    assert getattr(context, "state_calls", 0) == 1
    assert session_crypto.classify_snapshot(state_path.read_bytes()) == "envelope"

    transient = _pool(_config(tmp_path, persist=False))
    assert transient._state_path("anything") is None
    transient._save_context(context, "anything")
    assert getattr(context, "state_calls", 0) == 1  # persist=False ⇒ 不碰 context

    allowed = SimpleNamespace(
        request=SimpleNamespace(url="https://example.org"),
        continue_=MagicMock(),
        abort=MagicMock(),
    )
    pool._guard_route(allowed)
    allowed.continue_.assert_called_once()
    blocked = SimpleNamespace(
        request=SimpleNamespace(url="http://127.0.0.1/private"),
        continue_=MagicMock(),
        abort=MagicMock(),
    )
    pool._guard_route(blocked)
    blocked.abort.assert_called_once_with("blockedbyclient")


def test_browser_budget_diagnostic_lives_for_one_render_in_reused_context(tmp_path):
    from omnicrawler.core.errors import EgressBudgetExceededError, PolicyBlockedError

    pool = _pool(_config(tmp_path))
    # Simulate the three policy outcomes with no network or Windows driver dependency.
    denied_budget = EgressBudgetExceededError("budget")
    denied_policy = PolicyBlockedError("not in scope")
    pool.egress = SimpleNamespace(authorize=MagicMock(), record_response=MagicMock(), runtime_deadline=None)
    request = CrawlRequest("https://example.invalid/fixture", render=True)
    pages = []
    for refusal in (denied_budget, denied_policy, None):
        route = SimpleNamespace(request=SimpleNamespace(url=request.url), abort=MagicMock(), continue_=MagicMock())
        page = MagicMock(url=request.url)
        page.content.return_value = "<p>Verified</p>"

        def goto(*_args, page=page, route=route, refusal=refusal, **_kwargs):
            pool.egress.authorize.side_effect = refusal
            page.route.call_args.args[1](route)
            pool.egress.authorize.side_effect = None
            return SimpleNamespace(status=200)

        page.goto.side_effect = goto
        pages.append((page, route))
    context = SimpleNamespace(new_page=MagicMock(side_effect=[p for p, _ in pages]))
    contexts = {pool._context_key(request): context}
    browser = MagicMock()
    marks = [pool._render(browser, contexts, request).meta.get("browser_egress_budget_blocked") for _ in pages]
    assert marks == [True, None, None]
    assert context.new_page.call_count == 3 and not browser.mock_calls
    pages[0][1].abort.assert_called_once_with("blockedbyclient")
    pages[1][1].abort.assert_called_once_with("blockedbyclient")
    pages[2][1].continue_.assert_called_once_with()


class _RequestInfo:
    def __init__(self, method="POST", post_data='{"page": 2}', resource_type="xhr"):
        self.method = method
        self.post_data = post_data
        self.resource_type = resource_type
        self.headers = {
            "Accept": "application/json",
            "Authorization": "Bearer secret",
            "Referer": "https://example.org",
        }


class _ResponseInfo:
    def __init__(self, body=b'{"items": [1]}', content_type="application/json", request=None):
        self.url = "https://example.org/api/items"
        self.status = 200
        self.headers = {"content-type": content_type}
        self.request = request or _RequestInfo()
        self._body = body

    def body(self):
        return self._body


def test_api_capture_json_text_size_limits_and_redaction(tmp_path: Path) -> None:
    pool = _pool(_config(tmp_path, capture_limit=64))
    output: list[dict] = []
    pool._capture_response(_ResponseInfo(), output, document_url="https://example.org/")
    assert output[0]["json"] == {"items": [1]}
    assert output[0]["request_payload"] == {"page": 2}
    assert "Authorization" not in output[0]["request_headers"]

    pool._capture_response(
        _ResponseInfo(b"plain", "text/plain", _RequestInfo(method="GET", resource_type="fetch")),
        output, document_url="https://example.org/",
    )
    assert output[1]["text"] == "plain"

    pool._capture_response(_ResponseInfo(b"x" * 100), output, document_url="https://example.org/")
    assert output[2]["capture_skipped"] == "size_limit"

    invalid = _ResponseInfo(b"not-json")
    invalid.request = _RequestInfo(post_data="raw-payload")
    pool._capture_response(invalid, output, document_url="https://example.org/")
    assert output[3]["text"] == "not-json"
    assert output[3]["request_payload"] == "raw-payload"

    ignored = _ResponseInfo(b"html", "text/html", _RequestInfo(method="GET", resource_type="document"))
    pool._capture_response(ignored, output, document_url="https://example.org/")
    assert len(output) == 4


def test_browser_fetcher_close_invalid_engine_and_playwright_pool(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path)
    limiter = SimpleNamespace(wait=MagicMock())
    fetcher = BrowserFetcher(config, limiter=limiter)
    fake_pool = SimpleNamespace(close=MagicMock(), fetch=MagicMock())
    fetcher._playwright_pool = fake_pool
    fetcher.close()
    fake_pool.close.assert_called_once()
    fetcher.close()

    config.raw["browser"]["engine"] = "invalid"
    with pytest.raises(ValueError, match="browser.engine"):
        fetcher.fetch(CrawlRequest("https://example.org"))
    limiter.wait.assert_called()

    pytest.importorskip("playwright.sync_api")
    config.raw["browser"]["engine"] = "playwright"
    expected = FetchResult(
        CrawlRequest("https://example.org"),
        "https://example.org",
        200,
        {"content-type": "text/html"},
        b"<html/>",
        0.1,
    )
    pool_instance = SimpleNamespace(fetch=MagicMock(return_value=expected), close=MagicMock())
    monkeypatch.setattr("omnicrawler.browser_fetcher.PlaywrightPool", lambda *_args: pool_instance)
    fetcher._playwright_pool = None
    result = fetcher._playwright(CrawlRequest("https://example.org"))
    assert result is expected


# ── B5：browser.stealth_level 分级接线守卫 ────────────────────────────

def _context_init_scripts(config):
    pool = _pool(config)
    request = CrawlRequest("https://example.org")
    key = pool._context_key(request)
    context = pool._new_context(_Browser(), key, request)
    return list(context.init_scripts)


def test_stealth_level_off_disables_all_injection(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.raw.setdefault("browser", {})["stealth_level"] = "off"
    scripts = _context_init_scripts(config)
    assert scripts == [], f"off 不得注入任何脚本：{scripts}"


def test_stealth_level_low_injects_presentation_fixes_only(tmp_path: Path) -> None:
    """low = 呈现层修正（stealth.min.js + webdriver 隐藏），不做任何指纹伪造。"""
    config = _config(tmp_path)
    config.raw.setdefault("browser", {})["stealth_level"] = "low"
    scripts = _context_init_scripts(config)
    assert len(scripts) == 2, f"low 应恰好两条：{[str(s)[:60] for s in scripts]}"
    assert any(str(s).endswith("stealth.min.js") for s in scripts)
    assert any("webdriver" in str(s) for s in scripts)


def test_default_stealth_level_is_off(tmp_path: Path) -> None:
    """默认值必须是 off：不显式开启就不注入脚本（注入会让「我们是什么」不透明）。"""
    config = _config(tmp_path)
    config.raw.setdefault("browser", {}).pop("stealth_level", None)
    assert _context_init_scripts(config) == []


@pytest.mark.parametrize("level", ["medium", "high"])
def test_stealth_level_medium_and_high_are_presentation_only(
    tmp_path: Path, level: str
) -> None:
    """medium/high 与 low 等价：指纹伪造已删除，不得再叠加 canvas/webgl 脚本。

    ★ 这条钉的是「删掉的东西不许回来」：2026-12-05 之前 medium 会额外注入
    stealth_enhanced 的分级指纹脚本（第 3 条 init script）。
    """
    config = _config(tmp_path)
    config.raw.setdefault("browser", {})["stealth_level"] = level
    scripts = _context_init_scripts(config)
    assert len(scripts) == 2, f"{level} 应与 low 同为两条：{[str(s)[:60] for s in scripts]}"
    joined = " ".join(str(s) for s in scripts).lower()
    assert "canvas" not in joined and "webgl" not in joined, (
        f"{level} 不得注入指纹伪造脚本：{joined[:200]}"
    )


def test_validate_config_rejects_unknown_stealth_level(tmp_path: Path) -> None:
    """非法隐身等级必须 error（确定性判据），运行期不做静默回退。

    load_config 在校验失败时直接抛 ConfigParseError（fail-fast）。
    """
    import pytest

    from omnicrawler.core.config import load_config
    from omnicrawler.core.errors import ConfigParseError

    cfg_path = tmp_path / "bad.yaml"
    cfg_path.write_text(
        "project: {name: stealth, workspace: work/stealth}\n"
        "source: {kind: browser, seeds: ['https://example.org']}\n"
        "browser: {engine: playwright, stealth_level: bogus}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigParseError, match="stealth_level"):
        load_config(cfg_path)
