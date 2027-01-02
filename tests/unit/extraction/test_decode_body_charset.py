from __future__ import annotations

from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction.extractors import decode_body


def _result(body: bytes, headers: dict[str, str]) -> FetchResult:
    request = CrawlRequest("https://example.test/page")
    return FetchResult(request, request.url, 200, headers, body, 0)


def test_decode_body_honours_declared_header_charset_first() -> None:
    body = "<html><body>中文</body></html>".encode("gb18030")
    assert "中文" in decode_body(_result(body, {"content-type": "text/html; charset=gb18030"}))


def test_decode_body_uses_html_meta_when_header_has_no_charset() -> None:
    cases = (("gb18030", "第一页 中文", "第一页"), ("shift_jis", "日本語テスト", "日本語テスト"))
    for encoding, text, needle in cases:
        body = f"<html><head><meta charset=\"{encoding}\"></head><body>{text}</body></html>".encode(encoding)
        assert needle in decode_body(_result(body, {"content-type": "text/html"}))


def test_decode_body_uses_bom_and_handles_invalid_bytes() -> None:
    utf8 = b"\xef\xbb\xbf" + "<html><body>第一页</body></html>".encode()
    assert "第一页" in decode_body(_result(utf8, {"content-type": "text/html"}))
    utf16 = b"\xff\xfe" + "<html><body>第一页</body></html>".encode("utf-16-le")
    assert "第一页" in decode_body(_result(utf16, {"content-type": "text/html"}))
