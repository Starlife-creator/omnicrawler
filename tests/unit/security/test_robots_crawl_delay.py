"""robots 的 `Crawl-delay` 必须真的影响抓取节奏。

## 为什么

本仓一直只读 `Allow`/`Disallow`（**能不能抓**），**从没读过 `Crawl-delay`**（**抓多快**）。
而后者恰恰是站点最容易因此封禁我们的一项：允许路径写得很宽、但明确要求慢一点的站点很多。

`urllib.robotparser` 本来就解析了它（`parser.crawl_delay(agent)`），只是没人读。

## 判据

1. 只**提高**节奏下限，不降低用户配置的值（用户的 `delay_seconds` 是下限）；
2. 解析不出 / 没声明 ⇒ 不动（**不猜**一个默认值）；
3. 上限钳制 60 秒（真实站点偶有写 3600 的，照抄会让采集停摆一小时）；
4. 只读**已缓存**的 robots —— 取 `Crawl-delay` **不额外发网络请求**。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.security.policy import HostRateLimiter


def _entries(origin: str, seconds: float | None) -> None:
    pass


class _FakeLimiter(HostRateLimiter):
    """不真的 sleep 的限速器：只记录每次的等待间隔。"""

    def __init__(self, delay_seconds: float) -> None:
        super().__init__(delay_seconds)
        self.slept: list[float] = []

    def wait(self, url: str) -> None:  # type: ignore[override]
        host = url.split("//", 1)[-1].split("/", 1)[0].lower()
        with self._lock:
            self.slept.append(self._delay_for(host))


# ── 限速器：按主机下限 ───────────────────────────────────────────────────


def test_host_delay_raises_the_floor() -> None:
    limiter = _FakeLimiter(1.0)
    limiter.set_host_delay("https://slow.site/a", 10.0)
    limiter.wait("https://slow.site/a")
    limiter.wait("https://fast.site/a")
    assert limiter.slept == [10.0, 1.0]


def test_host_delay_never_lowers_the_configured_delay() -> None:
    """★ 站点说 0.1 秒、配置说 1 秒 ⇒ 仍然 1 秒。用户配置是下限。"""
    limiter = _FakeLimiter(1.0)
    limiter.set_host_delay("https://site.test/a", 0.1)
    limiter.wait("https://site.test/a")
    assert limiter.slept == [1.0]


def test_host_delay_can_be_cleared() -> None:
    limiter = _FakeLimiter(1.0)
    limiter.set_host_delay("https://site.test/a", 5.0)
    limiter.set_host_delay("https://site.test/a", None)
    limiter.wait("https://site.test/a")
    assert limiter.slept == [1.0]


def test_zero_or_negative_delay_is_treated_as_no_declaration() -> None:
    limiter = _FakeLimiter(1.0)
    limiter.set_host_delay("https://site.test/a", 0)
    limiter.wait("https://site.test/a")
    assert limiter.slept == [1.0]


# ── robots 侧：解析与缓存 ────────────────────────────────────────────────


def _policy(tmp_path: Path, *, delay_seconds: float = 1.0):
    import yaml

    from omnicrawler.core.config import load_config

    value = {
        "project": {"name": "robots-delay", "workspace": str(tmp_path / "ws")},
        "source": {"kind": "static_html", "seeds": ["https://site.test/"]},
        "http": {"resolve_dns": False, "respect_robots": True, "delay_seconds": delay_seconds},
    }
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    from omnicrawler.security.policy import RobotsPolicy

    return RobotsPolicy(load_config(path))


def _feed(monkeypatch, policy, body: str, origin: str = "https://site.test") -> None:
    import urllib.robotparser

    parser = urllib.robotparser.RobotFileParser(f"{origin}/robots.txt")
    parser.parse(body.splitlines())
    policy._record_crawl_delay(origin, parser)


def test_crawl_delay_is_read_and_exposed(tmp_path: Path, monkeypatch) -> None:
    policy = _policy(tmp_path)
    _feed(monkeypatch, policy, "User-agent: *\nDisallow: /private/\nCrawl-delay: 5\n")
    assert policy.crawl_delay_for("https://site.test/x") == 5.0


def test_missing_crawl_delay_is_none_not_a_guess(tmp_path: Path, monkeypatch) -> None:
    policy = _policy(tmp_path)
    _feed(monkeypatch, policy, "User-agent: *\nDisallow: /private/\n")
    assert policy.crawl_delay_for("https://site.test/x") is None


def test_crawl_delay_is_capped(tmp_path: Path, monkeypatch) -> None:
    """★ 站点写 3600 秒时钳到 60 —— 严格到不可用与安全无关。"""
    policy = _policy(tmp_path)
    _feed(monkeypatch, policy, "User-agent: *\nCrawl-delay: 3600\n")
    assert policy.crawl_delay_for("https://site.test/x") == 60.0


def test_crawl_delay_read_does_not_fetch(tmp_path: Path) -> None:
    """★ `crawl_delay_for` 只读缓存，不能因此触发网络请求。"""
    policy = _policy(tmp_path)
    assert policy.crawl_delay_for("https://never-loaded.test/x") is None
    assert policy.crawl_delays == {}


def test_fetch_stage_applies_the_declared_delay() -> None:
    """★ 装配守卫：`_fetch_checked_impl` 必须把声明值交给限速器。"""
    import inspect
    import textwrap

    from omnicrawler.pipeline import _fetch as module

    source = textwrap.dedent(inspect.getsource(module._PipelineFetch._fetch_checked_impl))
    assert "crawl_delay_for" in source, "抓取阶段没有读 robots 的 Crawl-delay"
    assert "set_host_delay" in source, "读到了却没有交给限速器"


# ── ★ 2026-12-04：上限可配 + 钳制必须可见 ───────────────────────────────


def _policy_with_cap(tmp_path: Path, cap):
    import yaml

    from omnicrawler.core.config import load_config

    value = {
        "project": {"name": "cap", "workspace": str(tmp_path / "ws")},
        "source": {"kind": "static_html", "seeds": ["https://site.test/"]},
        "http": {
            "resolve_dns": False,
            "respect_robots": True,
            "delay_seconds": 1.0,
            "crawl_delay_cap_seconds": cap,
        },
    }
    path = tmp_path / "cap.yaml"
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    from omnicrawler.security.policy import RobotsPolicy

    return RobotsPolicy(load_config(path))


@pytest.mark.parametrize(
    "cap,declared,expected",
    [
        (None, 3600, 60.0),      # 缺省上限 60
        (120, 3600, 120.0),      # 显式上限
        (120, 30, 30.0),         # 未超上限：原值
        (0, 3600, 3600.0),       # ★ 0 = 不设上限（完全照抄站点声明）
        (-1, 3600, 3600.0),      # 负数同 0
        ("bad", 3600, 60.0),     # 配置写坏 ⇒ 回落默认（不能失去保护）
    ],
)
def test_cap_semantics(tmp_path: Path, cap, declared: int, expected: float) -> None:
    policy = _policy_with_cap(tmp_path, cap)
    import urllib.robotparser

    parser = urllib.robotparser.RobotFileParser("https://site.test/robots.txt")
    parser.parse(["User-agent: *", f"Crawl-delay: {declared}"])
    policy._record_crawl_delay("https://site.test", parser)
    assert policy.crawl_delay_for("https://site.test/x") == pytest.approx(expected)


def test_clamp_is_visible_not_silent(tmp_path: Path, caplog) -> None:
    """★★ 钳制**必须**打 WARNING 并记进 `crawl_delay_clamps`。

    静默的"变慢"用户无法解释：「我配了 delay_seconds=1，为什么每页等一分钟？」
    而维护者也无从判断该调上限还是接受站点就是慢。
    """
    import logging
    import urllib.robotparser

    policy = _policy_with_cap(tmp_path, 60)
    parser = urllib.robotparser.RobotFileParser("https://site.test/robots.txt")
    parser.parse(["User-agent: *", "Crawl-delay: 3600"])

    with caplog.at_level(logging.WARNING):
        policy._record_crawl_delay("https://slow.test", parser)

    assert any("Crawl-delay" in record.getMessage() for record in caplog.records), (
        "钳制必须留下 WARNING"
    )
    clamped = policy.crawl_delay_clamp_for("https://slow.test/x")
    assert clamped == (3600.0, 60.0), clamped


def test_no_clamp_no_warning_and_no_record(tmp_path: Path, caplog) -> None:
    """★ 反向对照：未超上限时**不得**出现钳制警告，也不该留钳制记录。"""
    import logging
    import urllib.robotparser

    policy = _policy_with_cap(tmp_path, 60)
    parser = urllib.robotparser.RobotFileParser("https://site.test/robots.txt")
    parser.parse(["User-agent: *", "Crawl-delay: 5"])

    with caplog.at_level(logging.WARNING):
        policy._record_crawl_delay("https://fast.test", parser)

    assert not [r for r in caplog.records if "Crawl-delay" in r.getMessage()], (
        "未超上限不该报钳制"
    )
    assert policy.crawl_delay_clamp_for("https://fast.test/x") is None


def test_cap_zero_means_no_clamp(tmp_path: Path) -> None:
    """★ `cap=0` 是维护者显式要求"完全照抄站点声明"。"""
    import urllib.robotparser

    policy = _policy_with_cap(tmp_path, 0)
    parser = urllib.robotparser.RobotFileParser("https://site.test/robots.txt")
    parser.parse(["User-agent: *", "Crawl-delay: 3600"])
    policy._record_crawl_delay("https://slow.test", parser)
    assert policy.crawl_delay_for("https://slow.test/x") == pytest.approx(3600.0)
    assert policy.crawl_delay_clamp_for("https://slow.test/x") is None
