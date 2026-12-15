"""Example-guided recovery from local HTML. The original delivery is immutable."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..core.archived_source import read_archived_source
from ..core.utils import excel_safe
from ..extraction.extractors import decode_body
from ..extraction.html_tools import BeautifulSoup
from ..quality.delivery_privacy import KINDS, DeliveryPrivacy
from ..security.redaction import is_sensitive_query_name

Cancel = Callable[[], bool]
_PRIVACY = DeliveryPrivacy(enabled=True, kinds=frozenset(KINDS))
_TAGS = {"h1", "h2", "h3", "h4", "title", "span", "p", "strong", "time", "dd", "td", "div", "b", "a"}
_TOKEN = re.compile(r"[a-zA-Z_][\w-]{0,63}")


@dataclass(frozen=True)
class Lesson:
    path: Path
    owner: str
    field: str
    example: str
    answer: str = ""
    rule_file: Path | None = None


@dataclass(frozen=True)
class Rule:
    origin: str
    field: str
    tag: str
    css_class: str


@dataclass(frozen=True)
class Change:
    record_id: str
    url: str
    value: str
    sha256: str


@dataclass(frozen=True)
class Plan:
    lesson: Lesson
    rule: Rule
    changes: tuple[Change, ...]
    controls: int
    missing: int
    digests: tuple[str, ...]


def _check(cancel: Cancel) -> None:
    if cancel():
        raise InterruptedError("已取消补采")


def _digest(path: Path, cancel: Cancel) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError("缺少本次交付的本地普通文件")
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            _check(cancel)
            h.update(block)
    return h.hexdigest()


def _origin(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None:
        raise ValueError("示例必须来自 HTTP 或 HTTPS 网页")
    return f"{parsed.scheme}://{parsed.netloc.lower()}"


def _text(node: Any) -> str:
    return " ".join(node.get_text(" ", strip=True).split())


def _extract(doc: Any, rule: Rule) -> str:
    attrs = {"class": rule.css_class} if rule.css_class else {}
    matches = doc.find_all(rule.tag, attrs=attrs, limit=2)
    if len(matches) != 1:
        return ""
    node = matches[0]
    if node.find_parent(["script", "style", "template", "noscript"]) or node.has_attr("hidden"):
        return ""
    value = _text(node)
    if len(value) > 512 or _PRIVACY.sanitize({rule.field: value}) != {rule.field: value}:
        return ""
    return value


def _learn(doc: Any, lesson: Lesson, origin: str) -> Rule:
    if lesson.rule_file:
        with lesson.rule_file.open("rb") as stream:
            data = stream.read(512 * 1024 + 1)
        if len(data) > 512 * 1024:
            raise ValueError("复用文件过大")
        raw = json.loads(data)["rule"]
        rule = Rule(**raw)
        if (rule.origin != origin or rule.field != lesson.field or rule.tag not in _TAGS
                or (rule.css_class and not _TOKEN.fullmatch(rule.css_class))):
            raise ValueError("规则不适用于本站或当前字段")
        return rule
    answer = " ".join(lesson.answer.split())
    if not answer or len(answer) > 512:
        raise ValueError("请输入原网页中的正确值，最多 512 字")
    # Prefer a uniquely identifying class. Avoid copying the value as a constant.
    nodes = [n for n in doc.find_all(list(_TAGS), limit=5000) if n.string and _text(n) == answer]
    if not nodes or len(nodes) > 8:
        raise ValueError("无法从原页唯一定位该值，请换一条示例")
    for node in reversed(nodes):
        for token in [*node.get("class", [])[:8], ""]:
            if token and not _TOKEN.fullmatch(token):
                continue
            candidate = Rule(origin, lesson.field, node.name, token)
            if _extract(doc, candidate) == answer:
                return candidate
    raise ValueError("原页存在歧义或敏感信息，未生成规则")


def _records(lesson: Lesson, log: Path, cancel: Cancel) -> tuple[dict[str, dict[str, str]], int]:
    field = lesson.field
    chosen: dict[str, dict[str, str]] = {}
    missing = controls = 0
    with lesson.path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        headers = reader.fieldnames or []
        if ("__request__" in headers or len(set(headers)) != len(headers)
                or not {"record_id", "source_url", field} <= set(headers)
                or field in {"record_id", "source_url", "record_type", "created_at", "url", "run_id"}
                or is_sensitive_query_name(field) or _PRIVACY.sensitive_key(field)):
            raise ValueError("请选择有唯一列名的普通采集字段")
        for row in reader:
            _check(cancel)
            key = row["record_id"]
            if not key or None in row or None in row.values() or key in chosen:
                raise ValueError("记录标识重复、为空或 CSV 行宽异常")
            if not row[field].strip():
                missing += 1
                if missing <= 200 or key == lesson.example:
                    chosen[key] = row
            elif controls < 20:
                chosen[key] = row
                controls += 1
    sample = chosen.get(lesson.example)
    if not sample or sample[field].strip():
        raise ValueError("请先点击需要补采的空值记录")
    origin = _origin(sample["source_url"])
    chosen = {k: v for k, v in chosen.items() if _origin(v["source_url"]) == origin}
    seen: set[str] = set()
    urls = {row["source_url"] for row in chosen.values()}
    if len(urls) != len(chosen):
        raise ValueError("同一网页有多条记录，无法确认字段归属")
    with log.open(encoding="utf-8-sig") as stream:
        for line in stream:
            _check(cancel)
            record = json.loads(line)
            key = record.get("record_id")
            if record.get("source_url") in urls and key not in chosen:
                raise ValueError("原页对应多个条目，已停止批量补采")
            if key not in chosen:
                continue
            row = chosen[key]
            data = record["data"]
            if (key in seen or record["run_id"] != lesson.owner or row["source_url"] != record["source_url"]
                    or field not in data or str(data[field] if data[field] is not None else "").strip() != row[field].strip()):
                raise ValueError("交付归属或字段值不一致，请重新加载")
            seen.add(key)
            row["__request__"] = record["request_fingerprint"]
    if seen != chosen.keys():
        raise ValueError("缺少本次交付的原始记录")
    return chosen, missing


def preview(lesson: Lesson, cancel: Cancel = lambda: False) -> Plan:
    path = lesson.path
    if not lesson.owner.strip() or path.name != "records.csv" or path.parent.name != "output" or path.resolve() != path:
        raise ValueError("需要工作区 output 下的正式交付")
    if BeautifulSoup is None:
        raise ValueError("本机缺少 HTML 解析组件")
    log, responses = path.with_name("records.jsonl"), path.with_name("responses.csv")
    files = path, log, responses
    hashes = tuple(_digest(p, cancel) for p in files)
    chosen, missing = _records(lesson, log, cancel)
    urls = {r["source_url"] for r in chosen.values()}
    receipts: dict[str, dict[str, Any]] = {}
    with responses.open(encoding="utf-8-sig", newline="") as f:
        for response in csv.DictReader(f):
            _check(cancel)
            url = response["final_url"]
            if url in urls:
                if url in receipts:
                    raise ValueError("原页有多个响应版本，无法确认来源")
                receipts[url] = response
    workspace = path.parent.parent
    budget = 32 * 1024 * 1024

    def document(row: dict[str, str]) -> tuple[Any, str]:
        nonlocal budget
        _check(cancel)
        url = row["source_url"]
        receipt = receipts.get(url)
        if not receipt or receipt["status_code"] != "200" or not receipt["content_type"].startswith("text/html"):
            raise ValueError("缺少成功的 HTML 响应回执")
        source = dict(receipt, url=url, request_fingerprint=row["__request__"], size_bytes=int(receipt["size_bytes"]))
        result, stat = read_archived_source(workspace / "raw", workspace, source, min(budget, 2 * 1024 * 1024),
                                            label="HTML", suffixes={".html", ".htm"})
        budget -= stat.st_size
        return BeautifulSoup(decode_body(result), "html.parser"), receipt["content_sha256"]

    example = chosen[lesson.example]
    first, digest = document(example)
    rule = _learn(first, lesson, _origin(example["source_url"]))
    changes = []
    controls = 0
    for key, row in chosen.items():
        doc, sha = (first, digest) if key == lesson.example else document(row)
        value = _extract(doc, rule)
        if not value:
            continue
        if row[lesson.field].strip():
            if value != " ".join(row[lesson.field].split()):
                raise ValueError("规则与已有非空值冲突，已阻止合并。请换一条示例。")
            controls += 1
        else:
            changes.append(Change(key, row["source_url"], value, sha))
    if not changes:
        raise ValueError("没有可唯一提取的缺失值")
    if hashes != tuple(_digest(p, cancel) for p in files):
        raise ValueError("交付在复核期间发生变化")
    return Plan(lesson, rule, tuple(changes), controls, missing, hashes)


def merge(plan: Plan, selected: set[str], cancel: Cancel = lambda: False) -> Path:
    lesson = plan.lesson
    path = lesson.path
    approved = {c.record_id: c for c in plan.changes if c.record_id in selected}
    if not approved or approved.keys() != selected or preview(lesson, cancel) != plan:
        raise ValueError("预览已失效或未选中候选，请重新复核")
    folder = path.parent.parent / "reviews"
    if folder.resolve() != folder:
        raise ValueError("复核目录不能重定向")
    folder.mkdir(exist_ok=True)
    target = folder / uuid.uuid4().hex
    with tempfile.TemporaryDirectory(dir=folder) as staging:
        stage = Path(staging)
        output = stage / "reviewed.csv"
        with path.open(encoding="utf-8-sig", newline="") as f, output.open(
            "w", encoding="utf-8-sig", newline=""
        ) as out:
            reader = csv.reader(f)
            writer = csv.writer(out)
            header = next(reader)
            writer.writerow(header)
            key, col = header.index("record_id"), header.index(lesson.field)
            pending = set(selected)
            for row in reader:
                _check(cancel)
                identity = row[key]
                if identity in approved:
                    change = approved[identity]
                    pending.remove(identity)
                    row[col] = excel_safe(change.value, max_length=len(change.value))
                writer.writerow(row)
        if pending or plan.digests != tuple(_digest(path.with_name(name), cancel)
                                            for name in ("records.csv", "records.jsonl", "responses.csv")):
            raise ValueError("原始交付已改变，未发布复核版")
        receipt = {"rule": asdict(plan.rule), "run_id": lesson.owner, "source_hashes": plan.digests,
                   "example_id": lesson.example, "controls": plan.controls, "missing_before": plan.missing,
                   "missing_after": plan.missing - len(approved), "reused": lesson.rule_file is not None,
                   "changes": [asdict(c) for c in approved.values()], "csv_sha256": _digest(output, cancel)}
        (stage / "review.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
        _check(cancel)
        stage.rename(target)
    return target / "reviewed.csv"
