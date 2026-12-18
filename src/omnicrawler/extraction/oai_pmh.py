"""Parse the published OAI-PMH envelope and arXiv metadata."""

from __future__ import annotations

from typing import Any
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

from ..core.config import AppConfig
from ..core.models import ExtractedRecord, FetchResult, ProcessResult

_OAI = "{http://www.openarchives.org/OAI/2.0/}"
_ARXIV = "{http://arxiv.org/OAI/arXiv/}"


def list_records(body: bytes) -> Element | None:
    """Return the record-list envelope, or None for the protocol's empty reply."""
    try:
        root = SafeET.fromstring(body, forbid_dtd=True)
    except (ParseError, DefusedXmlException) as exc:
        raise ValueError("OAI-PMH 响应不是安全有效的 XML") from exc
    if root.tag != f"{_OAI}OAI-PMH":
        raise ValueError("响应缺少 OAI-PMH 命名空间或根节点")
    errors = root.findall(f"{_OAI}error")
    if errors:
        code = errors[0].get("code", "unknown")
        # An OAI-PMH reply contains errors or a successful verb response, not both.
        metadata = {f"{_OAI}responseDate", f"{_OAI}request", f"{_OAI}error"}
        if len(errors) == 1 and code == "noRecordsMatch" and all(child.tag in metadata for child in root):
            return None
        raise ValueError(f"OAI-PMH 协议错误（{code[:80]}）")
    records = root.find(f"{_OAI}ListRecords")
    if records is None:
        raise ValueError("OAI-PMH 响应缺少 ListRecords")
    return records


def resumption_token(records: Element | None) -> str:
    return "" if records is None else (records.findtext(f"{_OAI}resumptionToken", "") or "")


class OaiPmhProcessor:
    def __init__(self, _config: AppConfig) -> None:
        pass

    def process(self, result: FetchResult) -> ProcessResult:
        envelope = list_records(result.body)
        if envelope is None:
            # An explicit protocol empty is not the same as a bare ListRecords
            # without rows, or an XML error envelope served as an HTTP failure.
            return ProcessResult(confirmed_empty=result.status == 200)
        records = []
        for node in envelope.findall(f"{_OAI}record"):
            header = node.find(f"{_OAI}header")
            identifier = "" if header is None else (header.findtext(f"{_OAI}identifier", "") or "").strip()
            if header is None or not identifier:
                raise ValueError("OAI-PMH 记录缺少 header.identifier")
            data: dict[str, Any] = {"identifier": identifier, "datestamp": header.findtext(f"{_OAI}datestamp")}
            if header.get("status") == "deleted":
                data["status"] = "deleted"
            else:
                metadata = node.find(f"{_OAI}metadata/{_ARXIV}arXiv")
                if metadata is None:
                    raise ValueError("OAI-PMH 记录缺少 arXiv 元数据")
                title = metadata.find(f"{_ARXIV}title")
                authors = [
                    {field: text for field in ("keyname", "forenames", "suffix")
                     if (text := author.findtext(f"{_ARXIV}{field}"))}
                    for author in metadata.findall(f"{_ARXIV}authors/{_ARXIV}author")
                ]
                data.update(title=None if title is None else " ".join("".join(title.itertext()).split()),
                            authors=authors, categories=(metadata.findtext(f"{_ARXIV}categories") or "").split())
            records.append(ExtractedRecord(result.final_url, "oai_pmh_record", data, {"identifier": identifier}))
        return ProcessResult(records=records)
