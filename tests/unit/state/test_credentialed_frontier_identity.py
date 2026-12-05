"""B2-1：带凭据头的请求，frontier 终态必须真的落库。

判据来自一次实测（2026-12-05）：入队时落盘的是脱敏后的头
（`core.utils.redact_headers` 会删掉 authorization / cookie / `*-api-key`，
并把值里的 userinfo 与敏感 query 改写成 `<redacted>`），认领时用这些头重建请求
再重算指纹 ⇒ 指纹与行里的 fingerprint 分叉 ⇒ `mark_done` / `mark_failed` 影响 0 行。
全部静默：行永远停在 in_progress，`prepare_cycle` 每轮拉回 pending（每次 resume
重抓整站，而运行照样报 succeeded），per-URL 重试预算恒不扣减。

这里的每条用例都**带凭据头** —— 无头请求的指纹不参与脱敏，测不出这个缺陷。
"""
from __future__ import annotations

from pathlib import Path

from omnicrawler.core.models import CrawlRequest
from omnicrawler.state import StateStore

#: 覆盖 redact_headers 的两种改写：按头名删除（Authorization / Cookie / x-api-key）
#: 与按值改写（Referer 里的 userinfo + 敏感 query）。
CREDENTIAL_HEADERS = {
    "Authorization": "Bearer SECRET-TOKEN",
    "Cookie": "sid=SECRET-COOKIE",
    "X-Api-Key": "sk-SECRET-KEY",
    "Referer": "https://alice:pw@host.example/x?api_key=SECRET&sig=SECRET",
    "Accept": "text/html",
}


def _credentialed(url: str = "https://example.org/item") -> CrawlRequest:
    return CrawlRequest(url, headers=dict(CREDENTIAL_HEADERS))


def test_claim_keeps_the_row_identity_for_credentialed_requests(tmp_path: Path) -> None:
    """认领出去的请求必须与 frontier 行同身份 —— 不分叉。"""
    with StateStore(tmp_path / "state.sqlite3") as state:
        request = _credentialed()
        assert state.enqueue(request) is True

        claimed = state.claim(1)

        assert len(claimed) == 1, "带凭据头的请求必须能被认领"
        assert claimed[0].fingerprint == request.fingerprint
        # 落盘的头仍然是脱敏的：修指纹不得把凭据写回数据库。
        stored = state.rows("SELECT headers_json FROM frontier")[0]["headers_json"]
        for secret in ("SECRET-TOKEN", "SECRET-COOKIE", "SECRET-KEY", "SECRET"):
            assert secret not in stored


def test_mark_done_actually_lands_for_credentialed_requests(tmp_path: Path) -> None:
    """mark_done 必须影响恰好一行，且行进入终态（不是停在 in_progress）。"""
    with StateStore(tmp_path / "state.sqlite3") as state:
        request = _credentialed()
        state.enqueue(request)
        claimed = state.claim(1)[0]

        affected = state.mark_done(claimed.fingerprint)

        assert affected == 1
        row = state.rows("SELECT status FROM frontier WHERE fingerprint=?", (claimed.fingerprint,))[0]
        assert row["status"] == "done"


def test_mark_failed_lands_and_consumes_retry_budget(tmp_path: Path) -> None:
    """mark_failed 必须影响一行并递增 attempts —— 否则重试预算静默失效。"""
    with StateStore(tmp_path / "state.sqlite3") as state:
        request = _credentialed()
        state.enqueue(request)
        claimed = state.claim(1)[0]

        affected = state.mark_failed(claimed, RuntimeError("boom"), max_attempts=3, retryable=True)

        assert affected == 1
        row = state.rows("SELECT status, attempts FROM frontier WHERE fingerprint=?", (claimed.fingerprint,))[0]
        assert int(row["attempts"]) == 1
        assert row["status"] == "pending"  # 预算内：可重试


def test_resume_does_not_refetch_a_completed_credentialed_request(tmp_path: Path) -> None:
    """终态落库后 prepare_cycle（resume 入口）不得把该行拉回 pending。"""
    with StateStore(tmp_path / "state.sqlite3") as state:
        request = _credentialed()
        state.enqueue(request)
        claimed = state.claim(1)[0]
        assert state.mark_done(claimed.fingerprint) == 1

        state.prepare_cycle()

        assert state.claim(1) == [], "已完成的带凭据请求在 resume 时不得被重新认领"
        assert state.pending_count() == 0


def test_mark_done_reports_zero_for_an_unknown_fingerprint(tmp_path: Path) -> None:
    """空集合判据：不存在的指纹必须返回 0，而不是「看起来成功」。"""
    with StateStore(tmp_path / "state.sqlite3") as state:
        assert state.enqueue(_credentialed()) is True

        assert state.mark_done("0" * 64) == 0
        assert state.mark_failed(CrawlRequest("https://example.org/missing"), RuntimeError("x"), 3) == 0


def test_row_identity_is_not_inherited_by_discovered_children(tmp_path: Path) -> None:
    """钉住的行身份不得泄漏给子请求 —— 否则子请求会全部塌成父请求的指纹。

    守的是「为什么不把 _fingerprint_override 写进 meta」：meta 会被发现出的子请求
    整体继承（sources / site_adapters 都是 meta={**request.meta, ...}）。
    """
    with StateStore(tmp_path / "state.sqlite3") as state:
        request = _credentialed()
        state.enqueue(request)
        claimed = state.claim(1)[0]

        inherited = CrawlRequest(claimed.url + "/child", meta={**claimed.meta, "_api_pagination_generated": True})
        rewritten = claimed.with_url(claimed.url + "/other")

        assert inherited.fingerprint != claimed.fingerprint
        assert rewritten.fingerprint != claimed.fingerprint
        assert "_fingerprint_override" not in claimed.meta
        assert "_fingerprint_pin" not in claimed.meta


def test_uncredentialed_requests_are_unaffected(tmp_path: Path) -> None:
    """无凭据头的请求行为不变（既有守卫只覆盖这一档，这里确认没有回归）。"""
    with StateStore(tmp_path / "state.sqlite3") as state:
        request = CrawlRequest("https://example.org/plain")
        state.enqueue(request)
        claimed = state.claim(1)[0]

        assert claimed.fingerprint == request.fingerprint
        assert state.mark_done(claimed.fingerprint) == 1
        assert state.rows("SELECT status FROM frontier")[0]["status"] == "done"


def test_pin_rejects_an_empty_fingerprint() -> None:
    """钉空指纹等于把身份抹掉：必须拒绝，而不是让终态标记落空。"""
    import pytest

    request = _credentialed()
    with pytest.raises(ValueError):
        request.pin_fingerprint("")


if __name__ == "__main__":  # pragma: no cover - 便于单独运行
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
