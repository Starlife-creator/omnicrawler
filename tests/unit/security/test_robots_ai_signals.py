"""站点 AI / 索引声明：**只记录与提示，不自动拒绝**。

## 为什么只记录不拒绝（这是合规口径判断，需维护者确认）

1. 用户是**显式授权方** —— 他配置了 seeds、域名白名单、凭据。采集端擅自按草案字段
   拒绝，会与授权直接冲突，且用户无从解释「为什么这个站一条都没抓」。
2. `Content-Signal` **不是 IETF 标准**，`aipref` 仍是草案 —— 字段名与取值都可能变。
   按未定的字段做拒绝，等于把产品行为绑在一个会变的草案上。
3. 但**必须留痕**：不记录等于隐瞒，交付物里的合规叙述无法覆盖真实行为。

所以判据是双向的：
* **必须读到**（宽松匹配 + 未知键原样保留 —— 认不出不等于站点没说过话）；
* **必须留痕**（审计事件 + `quality/training_content_summary`）；
* **不得改变放行判定**（`allowed()` 的结果与声明无关）。
"""

from __future__ import annotations

import logging
from pathlib import Path

from omnicrawler.core.config import DEFAULTS, AppConfig
from omnicrawler.security.policy import RobotsPolicy
from omnicrawler.security.robots_signals import (
    RobotsSignals,
    parse_content_signal,
    parse_directives,
    parse_meta_robots,
    signals_from_headers,
    signals_from_robots_text,
)

ORIGIN = "https://site.test"


def _policy(tmp_path: Path, **http: object) -> RobotsPolicy:
    raw = {
        "project": {"name": "signals", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": [f"{ORIGIN}/"]},
        "http": {**DEFAULTS["http"], "respect_robots": True, **http},
    }
    return RobotsPolicy(AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path / "work"))


# ── Content-Signal ─────────────────────────────────────────────────────


def test_content_signal_pairs_are_parsed() -> None:
    assert parse_content_signal("ai-train=no, ai-input=no, search=yes") == {
        "ai-train": "no",
        "ai-input": "no",
        "search": "yes",
    }


def test_unknown_keys_are_kept_not_dropped() -> None:
    """★ 草案字段可能变：认不出的键必须原样保留，**丢掉的声明等于没读**。"""
    parsed = parse_content_signal("ai-train=no, future-thing=maybe, x.y=1")
    assert parsed["future-thing"] == "maybe"
    assert parsed["x.y"] == "1"


def test_first_declaration_wins_for_duplicate_keys() -> None:
    assert parse_content_signal("ai-train=no, ai-train=yes") == {"ai-train": "no"}


def test_malformed_segments_are_skipped_not_fatal() -> None:
    """★ 一条坏声明不该让整条头失效。"""
    assert parse_content_signal("ai-train=no, garbage, =, search=yes") == {
        "ai-train": "no",
        "search": "yes",
    }


def test_empty_content_signal_is_empty() -> None:
    assert parse_content_signal("") == {}


def test_absurdly_long_value_is_bounded() -> None:
    """★ 声明来自不可信响应：超长值不得把内存吃光。"""
    parsed = parse_content_signal("ai-train=no, " + "k=v " * 5000)
    assert parsed["ai-train"] == "no"
    assert len(parsed) < 200


# ── X-Robots-Tag / meta robots ──────────────────────────────────────────


def test_directives_are_lowercased_deduplicated_and_ordered() -> None:
    assert parse_directives("NoIndex, noai, NOINDEX") == ("noindex", "noai")


def test_bot_prefixed_directives_keep_their_prefix() -> None:
    """★ 保留前缀才能区分「这条是给谁的」，不把别的爬虫的指令算到我们头上。"""
    assert parse_directives("Googlebot: noimageai, noai") == ("googlebot:noimageai", "noai")


def test_meta_robots_is_read_from_html() -> None:
    html = '<html><head><meta name="robots" content="noindex, noai"></head></html>'
    assert parse_meta_robots(html) == ("noindex", "noai")


def test_meta_attributes_in_any_order_and_quote_style() -> None:
    html = "<meta content='noai' name=robots>"
    assert parse_meta_robots(html) == ("noai",)


def test_meta_bot_variants_are_read() -> None:
    html = '<meta name="googlebot" content="noimageai">'
    assert parse_meta_robots(html) == ("noimageai",)


def test_unrelated_meta_tags_are_not_declarations() -> None:
    """★ 不认任意 `name`：`viewport` 之类不是机器人声明。"""
    html = '<meta name="viewport" content="width=device-width"><meta name="description" content="x">'
    assert parse_meta_robots(html) == ()


def test_meta_scan_is_bounded() -> None:
    """★ 超多 meta 标签时停止扫描（无界输入护栏），而不是无限跑。"""
    html = '<meta name="viewport" content="x">' * 5000 + '<meta name="robots" content="noai">'
    assert parse_meta_robots(html) == ()


def test_truncated_document_still_yields_the_declaration() -> None:
    """★ 文档被截断时正则仍能读到声明（HTML 解析器会整体失败）。"""
    html = '<html><head><meta name="robots" content="noai">'
    assert parse_meta_robots(html) == ("noai",)


# ── 头容器 ─────────────────────────────────────────────────────────────


def test_headers_are_read_case_insensitively() -> None:
    signals = signals_from_headers({
        "Content-Signal": "ai-train=no",
        "X-Robots-Tag": "noindex, noai",
    })
    assert signals.content_signal == {"ai-train": "no"}
    assert signals.directives == ("noindex", "noai")


def test_unreadable_header_container_is_empty_not_a_crash() -> None:
    """★ 认不出的头容器按"没有声明"处理（不猜、不抛）。"""
    for container in (None, "a string", b"bytes", 42):
        assert signals_from_headers(container).is_empty


def test_repeated_headers_are_all_read() -> None:
    """★★ 同名头出现多次时**都要读**：转成 dict 会让后者覆盖前者 = 悄悄丢一条声明。"""
    signals = signals_from_headers([
        ("X-Robots-Tag", "noindex"),
        ("X-Robots-Tag", "noai"),
        ("Content-Signal", "ai-train=no"),
        ("Content-Signal", "search=yes"),
    ])
    assert signals.directives == ("noindex", "noai")
    assert signals.content_signal == {"ai-train": "no", "search": "yes"}


def test_robots_text_mirror_is_read() -> None:
    """★ 已有站点把 Content-Signal 镜像写进 robots.txt：宽松读，只记录。"""
    signals = signals_from_robots_text("User-agent: *\nContent-Signal: ai-train=no, search=yes\n")
    assert signals.content_signal == {"ai-train": "no", "search": "yes"}


def test_robots_text_ignores_comments() -> None:
    signals = signals_from_robots_text("# Content-Signal: ai-train=no\nUser-agent: *\n")
    assert signals.is_empty


# ── 语义（只用于提示）──────────────────────────────────────────────────


def test_ai_training_declined_is_detected_from_content_signal() -> None:
    assert RobotsSignals({"ai-train": "no"}).ai_training_declined() is True
    assert RobotsSignals({"ai-train": "yes"}).ai_training_declined() is False


def test_ai_training_declined_is_detected_from_directives() -> None:
    assert RobotsSignals({}, ("noai",)).ai_training_declined() is True
    assert RobotsSignals({}, ("googlebot:noimageai",)).ai_training_declined() is True
    assert RobotsSignals({}, ("index",)).ai_training_declined() is False


def test_indexing_declined_is_detected() -> None:
    assert RobotsSignals({}, ("noindex",)).indexing_declined() is True
    assert RobotsSignals({}, ("none",)).indexing_declined() is True
    assert RobotsSignals({}, ("all",)).indexing_declined() is False


def test_merge_prefers_the_first_declaration() -> None:
    first = RobotsSignals({"ai-train": "no"}, ("noai",))
    second = RobotsSignals({"ai-train": "yes", "search": "no"}, ("noindex",))
    merged = first.merge(second)
    assert merged.content_signal == {"ai-train": "no", "search": "no"}
    assert merged.directives == ("noai", "noindex")


def test_to_dict_is_json_ready() -> None:
    import json

    json.dumps(RobotsSignals({"ai-train": "no"}, ("noai",)).to_dict(), ensure_ascii=False)


# ── RobotsPolicy 集成：留痕但不改判定 ───────────────────────────────────


def test_declaration_is_recorded_on_the_policy(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    policy._record_signals(ORIGIN, "Content-Signal: ai-train=no\n", [("Content-Signal", "ai-train=no")])
    signals = policy.signals_for(f"{ORIGIN}/x")
    assert signals.content_signal == {"ai-train": "no"}
    assert signals.ai_training_declined() is True


def test_absent_declaration_clears_previous(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    policy._record_signals(ORIGIN, "Content-Signal: ai-train=no\n", [])
    assert policy.signals_for(f"{ORIGIN}/x").is_empty is False
    policy._record_signals(ORIGIN, "User-agent: *\nDisallow: /\n", [])
    assert policy.signals_for(f"{ORIGIN}/x").is_empty is True


def test_ai_decline_is_logged_as_a_hint_not_a_block(tmp_path: Path, caplog) -> None:
    """★ 提示必须出现在日志里，且**措辞说明不因此拒绝**。"""
    policy = _policy(tmp_path)
    with caplog.at_level(logging.INFO, logger="omnicrawler.security.policy"):
        policy._record_signals(ORIGIN, "", [("Content-Signal", "ai-train=no")])
    messages = [record.getMessage() for record in caplog.records]
    assert any("不因此拒绝" in message for message in messages), messages


def test_signals_for_never_fetches(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert policy.signals_for("https://never-loaded.test/x").is_empty is True
    assert policy.signals == {}


def test_signals_never_change_the_allow_decision(tmp_path: Path) -> None:
    """★★ 核心判据：声明**不得**改变放行判定（自动拒绝会与用户显式授权冲突）。

    用真实的 `allowed()` 走一遍：robots 允许该地址时，即使站点声明
    `ai-train=no` + `noindex`，结果仍是允许。
    """

    class _Response:
        headers = {"Content-Signal": "ai-train=no", "X-Robots-Tag": "noindex, noai"}

        def read(self, _limit: int = -1) -> bytes:
            return b"User-agent: *\nDisallow: /private/\n"

        def geturl(self) -> str:
            return f"{ORIGIN}/robots.txt"

        def __enter__(self) -> _Response:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    class _Opener:
        def open(self, _request: object, timeout: float | None = None) -> _Response:
            return _Response()

    class _Egress:
        def request(self, _url: str, **_kwargs: object):
            import contextlib

            return contextlib.nullcontext()

        def record_response(self, _size: int, **_kwargs: object) -> None:
            return None

        def _audit(self, *_args: object, **_kwargs: object) -> None:
            return None

    policy = RobotsPolicy(
        AppConfig(
            tmp_path / "task.yaml",
            tmp_path,
            {
                "project": {"name": "no-block", "workspace": "work"},
                "source": {"kind": "static_html", "seeds": [f"{ORIGIN}/"]},
                "http": {**DEFAULTS["http"], "respect_robots": True},
            },
            tmp_path / "work",
        ),
        opener=_Opener(),
        egress=_Egress(),
    )
    assert policy.allowed(f"{ORIGIN}/public") is True, "声明不得让抓取被拒"
    assert policy.signals_for(f"{ORIGIN}/public").ai_training_declined() is True
