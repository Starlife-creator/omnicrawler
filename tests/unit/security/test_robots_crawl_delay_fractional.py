"""分数 `Crawl-delay` 必须真的生效（标准库会把它静默丢掉）。

## 实测的缺陷

标准库 `urllib/robotparser.py` 解析 `Crawl-delay` 时是：

    if line[1].strip().isdigit():
        entry.delay = int(line[1])

`isdigit()` 对**小数**返回 False ⇒ `Crawl-delay: 0.5` / `2.5` 被**整条丢弃**，
`parser.crawl_delay()` 返回 `None`。而旧实现把 `None` 当成"站点没声明"，
于是直接 `pop` 掉、**不告警**，抓取按用户 `delay_seconds` 全速跑 ——
最容易导致封禁的一项恰好失效，且没有任何日志。

## 判据

1. 小数声明必须被读到（并留下 INFO：标准库丢弃了它，我们按 X 秒执行）；
2. 标准库能解析的整数声明必须与我们的读数**一致**（不一致 ⇒ WARNING）；
3. 钳制纪律不变：超上限必须 WARNING + 记 `crawl_delay_clamps`；
   **未超上限不得警告、不得留钳制记录**（双向）；
4. `crawl_delay_for` 仍然只读缓存、不发请求。
"""

from __future__ import annotations

import logging
import urllib.robotparser
from pathlib import Path

import pytest

from omnicrawler.core.config import DEFAULTS, AppConfig
from omnicrawler.security.policy import RobotsPolicy


def _policy(tmp_path: Path, **http: object) -> RobotsPolicy:
    raw = {
        "project": {"name": "fractional", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://site.test/"]},
        "http": {**DEFAULTS["http"], "respect_robots": True, **http},
    }
    return RobotsPolicy(AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path / "work"))


def _record(policy: RobotsPolicy, body: str, origin: str = "https://site.test") -> None:
    """按**生产路径**登记：标准库解析 + 我们的行扫描（text 一起给）。"""
    parser = urllib.robotparser.RobotFileParser(f"{origin}/robots.txt")
    parser.parse(body.splitlines())
    policy._record_crawl_delay(origin, parser, body)


# ── 缺陷本身：标准库确实丢小数 ──────────────────────────────────────────


def test_stdlib_really_drops_fractional_declarations() -> None:
    """★ 先钉住缺陷本身：否则下面的"我们读到了"只是自说自话。"""
    parser = urllib.robotparser.RobotFileParser("https://site.test/robots.txt")
    parser.parse(["User-agent: *", "Crawl-delay: 0.5"])
    assert parser.crawl_delay("OmniCrawler") is None, "标准库行为变了，本组用例的前提要重审"


@pytest.mark.parametrize("declared", ["0.5", "2.5", "1.25"])
def test_fractional_declaration_is_honoured(tmp_path: Path, declared: str) -> None:
    policy = _policy(tmp_path)
    _record(policy, f"User-agent: *\nDisallow: /private/\nCrawl-delay: {declared}\n")
    assert policy.crawl_delay_for("https://site.test/x") == pytest.approx(float(declared))


def test_fractional_declaration_is_logged_not_silent(tmp_path: Path, caplog) -> None:
    """★ 站点声明被标准库丢弃这件事必须留痕（INFO），否则用户无从解释节奏变化。"""
    policy = _policy(tmp_path)
    with caplog.at_level(logging.INFO, logger="omnicrawler.security.policy"):
        _record(policy, "User-agent: *\nCrawl-delay: 0.5\n")
    messages = [record.getMessage() for record in caplog.records]
    assert any("0.5" in message and "标准库" in message for message in messages), messages


def test_integer_declaration_matches_the_library(tmp_path: Path, caplog) -> None:
    """★ 反向对照：标准库能解析时**不得**出现"不一致"警告。"""
    policy = _policy(tmp_path)
    with caplog.at_level(logging.WARNING, logger="omnicrawler.security.policy"):
        _record(policy, "User-agent: *\nCrawl-delay: 5\n")
    assert policy.crawl_delay_for("https://site.test/x") == pytest.approx(5.0)
    assert not [r for r in caplog.records if "不一致" in r.getMessage()], caplog.records


def test_disagreement_between_two_reads_warns(tmp_path: Path, caplog) -> None:
    """★ 同一份文件两个读数 ⇒ 必须 WARNING（不能悄悄取其中一个）。

    构造：`Crawl-delay: 1` 后跟 `Crawl-delay: 2.5` —— 标准库留下 1（后一条被
    `isdigit` 丢掉），行扫描取最后一条声明 2.5。
    """
    policy = _policy(tmp_path)
    with caplog.at_level(logging.WARNING, logger="omnicrawler.security.policy"):
        _record(policy, "User-agent: *\nCrawl-delay: 1\nCrawl-delay: 2.5\n")
    assert policy.crawl_delay_for("https://site.test/x") == pytest.approx(2.5)
    assert any("不一致" in record.getMessage() for record in caplog.records), caplog.records


def test_fractional_declaration_below_cap_never_warns(tmp_path: Path, caplog) -> None:
    """★ 双向判据：未超上限 ⇒ **不得**警告、**不得**留钳制记录。"""
    policy = _policy(tmp_path, crawl_delay_cap_seconds=60)
    with caplog.at_level(logging.WARNING, logger="omnicrawler.security.policy"):
        _record(policy, "User-agent: *\nCrawl-delay: 0.5\n")
    assert not [r for r in caplog.records if "Crawl-delay" in r.getMessage()], caplog.records
    assert policy.crawl_delay_clamp_for("https://site.test/x") is None


def test_fractional_declaration_above_cap_is_clamped_and_visible(tmp_path: Path, caplog) -> None:
    """★ 超上限 ⇒ WARNING + `crawl_delay_clamps`，小数同样适用。"""
    policy = _policy(tmp_path, crawl_delay_cap_seconds=2)
    with caplog.at_level(logging.WARNING, logger="omnicrawler.security.policy"):
        _record(policy, "User-agent: *\nCrawl-delay: 2.5\n")
    assert policy.crawl_delay_for("https://site.test/x") == pytest.approx(2.0)
    assert policy.crawl_delay_clamp_for("https://site.test/x") == (2.5, 2.0)
    assert any("Crawl-delay" in record.getMessage() for record in caplog.records), caplog.records


def test_cap_zero_means_no_clamp_for_fractions(tmp_path: Path) -> None:
    policy = _policy(tmp_path, crawl_delay_cap_seconds=0)
    _record(policy, "User-agent: *\nCrawl-delay: 3600.5\n")
    assert policy.crawl_delay_for("https://site.test/x") == pytest.approx(3600.5)
    assert policy.crawl_delay_clamp_for("https://site.test/x") is None


def test_group_selection_matches_the_library(tmp_path: Path) -> None:
    """★ 本仓 UA 专属分组的分数声明必须优先于默认分组（与标准库同一选择顺序）。"""
    policy = _policy(tmp_path, user_agent="OmniCrawler")
    body = "User-agent: OmniCrawler\nCrawl-delay: 1.5\n\nUser-agent: *\nCrawl-delay: 9\n"
    _record(policy, body)
    assert policy.crawl_delay_for("https://site.test/x") == pytest.approx(1.5)


def test_group_without_rule_lines_is_skipped_like_the_library(tmp_path: Path) -> None:
    """★ 只有 UA 行、没有任何规则行的分组，标准库**丢弃**它 —— 我们必须一致。

    否则「本 UA 没声明」会被我们读成 `None`，而标准库会继续落到默认分组。
    """
    policy = _policy(tmp_path, user_agent="OmniCrawler")
    body = "User-agent: OmniCrawler\n\nUser-agent: *\nCrawl-delay: 7\n"
    _record(policy, body)
    assert policy.crawl_delay_for("https://site.test/x") == pytest.approx(7.0)


def test_declaration_outside_any_group_is_ignored(tmp_path: Path) -> None:
    """★ `Crawl-delay` 出现在任何 `User-agent` 之前 ⇒ 忽略（标准库同样忽略）。"""
    policy = _policy(tmp_path)
    _record(policy, "Crawl-delay: 3.5\nUser-agent: *\n")
    assert policy.crawl_delay_for("https://site.test/x") is None


def test_comment_after_the_value_is_stripped(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    _record(policy, "User-agent: *\nCrawl-delay: 1.25 # 半秒多\n")
    assert policy.crawl_delay_for("https://site.test/x") == pytest.approx(1.25)


@pytest.mark.parametrize("declared", ["abc", "1.2.3", "-1", "1e3", ""])
def test_unparsable_declarations_are_not_guessed(tmp_path: Path, declared: str) -> None:
    """★ 认不出的形态一律"没声明"（不猜默认值，也不猜 0）。"""
    policy = _policy(tmp_path)
    _record(policy, f"User-agent: *\nCrawl-delay: {declared}\n")
    assert policy.crawl_delay_for("https://site.test/x") is None


def test_reading_the_delay_never_fetches(tmp_path: Path) -> None:
    """★ `crawl_delay_for` 只读缓存：没加载过的 origin 不发请求、返回 None。"""
    policy = _policy(tmp_path)
    assert policy.crawl_delay_for("https://never-loaded.test/x") is None
    assert policy.crawl_delays == {}


def test_absent_declaration_clears_previous_value(tmp_path: Path) -> None:
    """★ 站点撤掉声明后重验证，旧值必须清掉（否则会一直按旧节奏跑）。"""
    policy = _policy(tmp_path)
    _record(policy, "User-agent: *\nCrawl-delay: 0.5\n")
    assert policy.crawl_delay_for("https://site.test/x") == pytest.approx(0.5)
    _record(policy, "User-agent: *\nDisallow: /private/\n")
    assert policy.crawl_delay_for("https://site.test/x") is None
