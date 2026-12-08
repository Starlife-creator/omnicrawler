"""Opt-in market-backed extractor for an already acquired HTML document."""
from __future__ import annotations

from collections.abc import Callable

from ..core.config import AppConfig
from ..core.models import ExtractedRecord, FetchResult, ProcessResult


class ArticleComponentExtractor:
    def __init__(self, config: AppConfig, *, decode_body: Callable[[FetchResult], str]) -> None:
        self.config = config
        self._decode_body = decode_body

    def process(self, result: FetchResult) -> ProcessResult:
        # Import only when selected; registering the extractor adds no dependency.
        from ..services.article_component import MAX_HTML, extract_article

        if len(result.body) > MAX_HTML:
            raise ValueError("正文组件的 HTML 输入超过 2 MiB；未截断")
        if result.content_type not in {"text/html", "application/xhtml+xml"}:
            raise ValueError("component-article 只处理 HTML；此响应不是 HTML")
        extract = self.config.section("extract")
        if extract.get("fields") or extract.get("item_selector"):
            raise ValueError("component-article 不接受字段或列表选择器；请使用原提取器以保留选择规则")
        text, receipt = extract_article(self.config.root, self._decode_body(result))
        return ProcessResult(records=[ExtractedRecord(result.final_url, "article", {"text": text},
                             {"article_extraction": receipt, "source_sha256": result.content_hash})])
