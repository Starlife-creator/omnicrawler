"""Bounded date and DOI selection over existing paper metadata."""
from __future__ import annotations

import re
from datetime import date
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from ..i18n import _
from .errors import CollectionContractMismatchError, ParameterValidationError
from .models import FetchResult

TEMPLATE_ID = "scenarios/paper-metadata-selection"
FILTER_KEY = "paper_metadata"
PARAMETERS = ("published_from", "published_through", "doi_list")
FIELDS = {"doi": {"path": "doi", "required": True},
          "publication_date": {"path": "publication_date", "required": True},
          "title": {"path": "title", "required": True}}
ITEM_PATH = "$.papers[*]"
_DOI = re.compile(r"10\.[0-9]{4,9}/[A-Z0-9][A-Z0-9._;()/:+-]{0,199}", re.IGNORECASE | re.ASCII)
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def paper_date(value: Any) -> date:
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError(_("发布日期必须为有效的 YYYY-MM-DD 日期。"))


def paper_doi(value: Any) -> str:
    if isinstance(value, str) and _DOI.fullmatch(value):
        return value.lower()
    raise ValueError(_("论文 DOI 须为原始标识符，不能是网址。"))


def normalize_filter(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(PARAMETERS):
        raise ValueError(_("须同时填写起止发布日期与 DOI 列表。"))
    def required_date(key: str) -> date:
        try:
            return paper_date(value[key])
        except ValueError as exc:
            raise ParameterValidationError(key, str(exc)) from exc

    first, last = (required_date(key) for key in PARAMETERS[:2])
    if first > last:
        raise ParameterValidationError("published_through", _("结束日期不能早于开始日期。"))
    dois = value["doi_list"]
    if not isinstance(dois, list) or not 1 <= len(dois) <= 50:
        raise ParameterValidationError("doi_list", _("请输入 1 至 50 个互不重复的 DOI。"))
    try:
        canonical = sorted(paper_doi(item) for item in dois)
    except ValueError as exc:
        raise ParameterValidationError("doi_list", str(exc)) from exc
    if len(set(canonical)) != len(canonical):
        raise ParameterValidationError("doi_list", _("请输入 1 至 50 个互不重复的 DOI。"))
    return {PARAMETERS[0]: first.isoformat(), PARAMETERS[1]: last.isoformat(), "doi_list": canonical}


def check_workflow(raw: dict[str, Any]) -> None:
    """Fail closed before reading input if attachments, AI, or unrelated inputs are enabled."""
    def section(name: str) -> dict[str, Any]:
        value = raw.get(name, {})
        if isinstance(value, dict):
            return value
        raise ValueError(_("论文元数据配置结构无效。"))

    extract = raw.get("extract", {})
    if not isinstance(extract, dict) or FILTER_KEY not in extract:
        return
    normalize_filter(extract[FILTER_KEY])
    source = section("source")
    seeds = source.get("seeds")
    seed = seeds[0] if isinstance(seeds, list) and len(seeds) == 1 and isinstance(seeds[0], str) else None
    target = urlsplit(seed) if seed is not None else None
    port = target.port if target is not None else None
    pdf = section("processors").get("pdf", {})
    if (seed is None or target is None or target.scheme not in {"http", "https"} or not target.hostname
            or port == 0 or target.username is not None or target.password is not None or target.fragment
            or any(c.isspace() or not c.isprintable() for c in seed)
            or source.get("kind") != "rest" or source.get("method", "GET") != "GET"
            or any(source.get(key) for key in ("params", "payload", "pagination", "headers", "auth_check",
                                              "login", "seed_template_overrides", "local_files"))
            or type(section("crawl").get("max_pages")) is not int or section("crawl")["max_pages"] != 1
            or type(section("http").get("max_redirects")) is not int or section("http")["max_redirects"] != 0
            or section("http").get("auto_browser_fallback") is not False
            or section("incremental").get("archive_raw") is not False
            or section("download").get("enabled") is not False
            or not isinstance(pdf, dict) or pdf.get("enabled") is not False
            or section("ai").get("mode") != "disabled" or section("auth").get("provider")
            or extract.get("mode") != "json" or extract.get("item_path") != ITEM_PATH
            or extract.get("fields") != FIELDS
            or any(extract.get(key) for key in ("extractor", "processor", "parser", "embedded_json",
                                               "processor_options", "json_columnar", "plugin_batch", "enrich", "scene"))):
        raise ValueError(_("论文元数据只支持一个已授权的只读 JSON 入口；不能启用解析器、附件下载、PDF 或 AI。"))


def check_response(result: FetchResult, seeds: list[str]) -> None:
    """Reject wrong response types before the ordinary binary delivery arm."""
    def endpoint(url: str) -> tuple[Any, ...]:
        parts = urlsplit(url)
        # The REST source encodes query pairs before issuing its GET. Compare
        # those same ordered pairs; do not normalize distinct paths or targets.
        return parts.scheme, parts.netloc, parts.path or "/", parse_qsl(parts.query, keep_blank_values=True), parts.fragment

    mime = result.content_type
    expected = endpoint(seeds[0]) if len(seeds) == 1 else None
    if (endpoint(result.final_url) != expected or endpoint(result.request.url) != expected
            or result.request.kind != "page" or result.request.method != "GET" or result.request.render
            or result.status not in (200, 304)
            or (result.status == 200 and mime != "application/json"
                and not (mime.startswith("application/") and mime.endswith("+json")))):
        raise CollectionContractMismatchError(_("论文元数据入口未返回预期的 JSON 对象；未保存附件。"))


def selected_papers(payload: Any, filters: Any) -> list[tuple[int, dict[str, Any]]]:
    checked = normalize_filter(filters)
    papers = payload.get("papers") if isinstance(payload, dict) else None
    if not isinstance(papers, list):
        raise CollectionContractMismatchError(_("未找到已声明的论文元数据列表。"))
    first, last, wanted = (checked[key] for key in PARAMETERS)
    selected = []
    for index, row in enumerate(papers, start=1):
        if not isinstance(row, dict):
            raise CollectionContractMismatchError(_("论文元数据行不是对象。"))
        try:
            published = paper_date(row.get("publication_date")).isoformat()
            doi = paper_doi(row.get("doi"))
        except ValueError as exc:
            raise CollectionContractMismatchError(str(exc)) from exc
        title = row.get("title")
        if not isinstance(title, str) or not title.strip():
            raise CollectionContractMismatchError(_("论文元数据缺少标题。"))
        if first <= published <= last and doi in wanted:
            selected.append((index, row))
    return selected
