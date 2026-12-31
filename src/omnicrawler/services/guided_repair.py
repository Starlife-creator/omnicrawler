"""Example-guided recovery from local HTML. The original delivery is immutable."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..core.archived_source import read_archived_source
from ..core.file_lock import file_lock
from ..core.utils import atomic_write, excel_safe, utcnow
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
    review_digest: str = ""
    unresolved: tuple[str, ...] = ()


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


def _rule_withdrawn(review_file: Path, data: bytes) -> bool:
    """Check this review and same-workspace copies/links by approved digest."""
    if review_file.with_name("withdrawn.json").exists():
        return True
    folder = review_file.parent.parent
    if folder.name != "reviews":
        return False
    digest = hashlib.sha256(data).hexdigest()
    for marker in folder.glob("*/withdrawn.json"):
        if marker == review_file.with_name("withdrawn.json") or marker.is_symlink() or not marker.is_file():
            continue
        try:
            if marker.stat().st_size > 64 * 1024:
                continue
            recorded = json.loads(marker.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(recorded, dict) and recorded.get("review_sha256") == digest:
            return True
    return False


def _validate_withdrawal_receipt(payload: Any, csv_sha256: str) -> None:
    required = {"rule", "run_id", "source_hashes", "example_id", "controls",
                "missing_before", "missing_after", "reused", "changes", "csv_sha256"}
    if not isinstance(payload, dict) or not required.issubset(payload):
        raise ValueError("教学规则回执不完整")
    if payload.get("csv_sha256") != csv_sha256:
        raise ValueError("人工复核版与回执摘要不一致")
    raw = payload["rule"]
    if not isinstance(raw, dict) or set(raw) != {"origin", "field", "tag", "css_class"}:
        raise ValueError("教学规则文件损坏")
    if not all(isinstance(value, str) for value in raw.values()):
        raise ValueError("教学规则文件损坏")
    try:
        rule = Rule(**raw)
        same_origin = _origin(rule.origin) == rule.origin
    except (TypeError, ValueError):
        raise ValueError("教学规则文件损坏") from None
    if not same_origin or not rule.field or rule.tag not in _TAGS or (
            rule.css_class and not _TOKEN.fullmatch(rule.css_class)):
        raise ValueError("教学规则文件损坏")
    hashes, changes = payload["source_hashes"], payload["changes"]
    hexes = isinstance(hashes, list) and len(hashes) == 3 and all(
        isinstance(item, str) and len(item) == 64 and all(ch in "0123456789abcdef" for ch in item)
        for item in hashes)
    shaped = isinstance(changes, list) and all(
        isinstance(change, dict) and set(change) == {"record_id", "url", "value", "sha256"}
        for change in changes)
    if not hexes or not shaped:
        raise ValueError("教学规则回执不完整")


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


def _scope(review: Path) -> str:
    # Keep new consent local to the approved receipt, without exporting its path.
    return hashlib.sha256(os.fsencode(os.path.normcase(review))).hexdigest()


def _teaching_lock_path(source: Path) -> Path:
    lock = source.parent.parent / ".teaching.lock"
    if source.name != "review.json" or lock.parent.name != "reviews" or lock.is_symlink():
        raise ValueError("请选择原始复核目录中的教学规则")
    return lock


def _read_rule(path: Path, field: str, origin: str, cancel: Cancel) -> tuple[Rule, str]:
    try:
        review_file = path.resolve(strict=True)
    except OSError:
        raise ValueError("规则文件不存在或不可读") from None
    if not review_file.is_file():
        raise ValueError("规则文件不存在或不可读")
    with review_file.open("rb") as stream:
        data = stream.read(512 * 1024 + 1)
    if len(data) > 512 * 1024:
        raise ValueError("复用文件过大")
    if _rule_withdrawn(review_file, data):
        raise ValueError("该教学规则已撤回，不能复用。")
    payload = json.loads(data)
    if not isinstance(payload, dict) or not isinstance(payload.get("rule"), dict):
        raise ValueError("规则文件缺少可用规则")
    if ("teaching_consent" in payload or "teaching_scope" in payload) and payload.get("teaching_consent") is not True:
        raise ValueError("该纠正未同意用于长期教学，不能复用。")
    if (review_file.name != "review.json" or review_file.parent.parent.name != "reviews"
            or ("teaching_scope" in payload and payload["teaching_scope"] != _scope(review_file))):
        raise ValueError("请选择原始复核目录中的教学规则。迁移后请重新确认。")
    _validate_withdrawal_receipt(payload, _digest(review_file.with_name("reviewed.csv"), cancel))
    rule = Rule(**payload["rule"])
    if rule.origin != origin or rule.field != field:
        raise ValueError("规则不适用于本站或当前字段")
    return rule, hashlib.sha256(data).hexdigest()


def _learn(doc: Any, lesson: Lesson, origin: str) -> Rule:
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


def _native_selector_missing(record: dict[str, Any], field: str) -> bool:
    """An empty CSV cell alone cannot prove a declared field was missing."""
    if record.get("record_type") != "html_item":
        return False
    evidence = record.get("evidence")
    if not isinstance(evidence, dict):
        return False
    quality, field_evidence = evidence.get("_quality"), evidence.get(field)
    if not isinstance(quality, dict) or not isinstance(field_evidence, dict):
        return False
    missing, checks = quality.get("missing_fields"), quality.get("field_checks")
    if not isinstance(missing, list) or field not in missing or not isinstance(checks, dict):
        return False
    checked, rule = checks.get(field), field_evidence.get("rule")
    selector, matches = field_evidence.get("selector"), field_evidence.get("matches")
    return (
        isinstance(checked, dict) and checked.get("presence") == "missing"
        and isinstance(rule, dict) and isinstance(selector, str) and bool(selector.strip())
        and rule.get("selector") == selector and type(matches) is int and matches == 0
        and "raw_value" in field_evidence and field_evidence["raw_value"] is None
        and "clean_value" in field_evidence and field_evidence["clean_value"] is None
    )


def _records(lesson: Lesson, log: Path, cancel: Cancel) -> tuple[dict[str, dict[str, str]], int, dict[str, str]]:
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
    absent: dict[str, str] = {}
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
            if not isinstance(data, dict):
                raise ValueError("交付归属或字段值不一致，请重新加载")
            csv_value = row[field].strip()
            agrees = (str(data[field] if data[field] is not None else "").strip() == csv_value
                      if field in data else not csv_value and _native_selector_missing(record, field))
            if (key in seen or record["run_id"] != lesson.owner or row["source_url"] != record["source_url"]
                    or not agrees):
                raise ValueError("交付归属或字段值不一致，请重新加载")
            seen.add(key)
            if field not in data:
                absent[key] = record["evidence"][field]["selector"]
            row["__request__"] = record["request_fingerprint"]
    if seen != chosen.keys():
        raise ValueError("缺少本次交付的原始记录")
    return chosen, missing, absent


def _require_native_archive(
    lesson: Lesson,
    workspace: Path,
    rows: dict[str, dict[str, str]],
    absent: dict[str, str],
    receipts: dict[str, dict[str, Any]],
    cancel: Cancel,
) -> None:
    """Require host evidence for absent JSONL keys, never just exported shape."""
    if not absent:
        return
    failure = "原运行没有这个缺失字段的内置 HTML 回执，请重新运行并复核"
    database = workspace / "state.sqlite3"
    try:
        info = database.lstat()
        if (not stat.S_ISREG(info.st_mode) or database.resolve() != database
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError(failure)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            for key in absent:
                _check(cancel)
                row = rows[key]
                fingerprint, url = row["__request__"], row["source_url"]
                receipt = receipts.get(url)
                if not receipt:
                    raise ValueError(failure)
                entry = connection.execute(
                    """SELECT CASE WHEN length(s.payload_json) <= 32768 THEN s.payload_json END,
                              CASE WHEN length(r.data_json) <= 1048576 THEN r.data_json END,
                              CASE WHEN length(r.evidence_json) <= 1048576 THEN r.evidence_json END
                         FROM records AS r
                         JOIN runs AS n USING(run_id)
                         JOIN stage_checkpoints AS s ON s.run_id = r.run_id
                        WHERE r.run_id = ? AND r.record_id = ? AND r.request_fingerprint = ?
                          AND r.source_url = ? AND r.record_type = 'html_item'
                          AND n.status = 'succeeded' AND n.finished_at IS NOT NULL
                          AND s.stage = 'extract' AND s.idempotency_key = ? AND s.status = 'succeeded'""",
                    (lesson.owner, key, fingerprint, url, "step:" + fingerprint),
                ).fetchone()
                if not entry or any(not isinstance(value, str) for value in entry):
                    raise ValueError(failure)
                proof, data, evidence = (json.loads(value) for value in entry)
                if (not isinstance(proof, dict) or proof.get("builtin_html") is not True
                        or proof.get("input_material") != "local_archive_written"
                        or proof.get("input_content_sha256") != receipt["content_sha256"]
                        or not isinstance(data, dict) or lesson.field in data
                        or not _native_selector_missing({"record_type": "html_item", "evidence": evidence}, lesson.field)
                        or evidence[lesson.field]["selector"] != absent[key]):
                    raise ValueError(failure)
    except InterruptedError:
        raise
    except (OSError, sqlite3.Error, KeyError, ValueError):
        raise ValueError(failure) from None


def preview(lesson: Lesson, cancel: Cancel = lambda: False) -> Plan:
    path = lesson.path
    if not lesson.owner.strip() or path.name != "records.csv" or path.parent.name != "output" or path.resolve() != path:
        raise ValueError("需要工作区 output 下的正式交付")
    if BeautifulSoup is None:
        raise ValueError("本机缺少 HTML 解析组件")
    log, responses = path.with_name("records.jsonl"), path.with_name("responses.csv")
    files = path, log, responses
    hashes = tuple(_digest(p, cancel) for p in files)
    chosen, missing, absent = _records(lesson, log, cancel)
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
    _require_native_archive(lesson, workspace, chosen, absent, receipts, cancel)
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
    origin = _origin(example["source_url"])
    review_digest = ""
    if lesson.rule_file:
        rule, review_digest = _read_rule(lesson.rule_file, lesson.field, origin, cancel)
    else:
        rule = _learn(first, lesson, origin)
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
    resolved = {change.record_id for change in changes}
    unresolved = tuple(sorted(key for key, row in chosen.items()
                              if not row[lesson.field].strip() and key not in resolved))
    return Plan(lesson, rule, tuple(changes), controls, missing, hashes, review_digest, unresolved)


def merge(plan: Plan, selected: set[str], cancel: Cancel = lambda: False, *, teach: bool = False) -> Path:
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
        receipt = {"rule": asdict(plan.rule), "run_id": lesson.owner, "source_hashes": plan.digests,
                   "example_id": lesson.example, "controls": plan.controls, "missing_before": plan.missing,
                   "missing_after": plan.missing - len(approved), "reused": lesson.rule_file is not None,
                   "teaching_consent": teach is True, "teaching_scope": _scope(target / "review.json"),
                   "changes": [asdict(c) for c in approved.values()], "csv_sha256": _digest(output, cancel)}
        (stage / "review.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
        _check(cancel)
        def publish() -> None:
            if pending or plan.digests != tuple(_digest(path.with_name(name), cancel)
                                                for name in ("records.csv", "records.jsonl", "responses.csv")):
                raise ValueError("原始交付已改变，未发布复核版")
            _check(cancel)
            stage.rename(target)

        if lesson.rule_file:
            source = lesson.rule_file.resolve(strict=True)
            with file_lock(_teaching_lock_path(source)):
                rule, digest = _read_rule(source, lesson.field, plan.rule.origin, cancel)
                if (rule, digest) != (plan.rule, plan.review_digest):
                    raise ValueError("教学回执已变更，请重新预览")
                publish()
        else:
            publish()
    return target / "reviewed.csv"


def withdraw_teaching(review_file: Path) -> Path:
    """Withdraw a saved teaching rule; keep its reviewed manual correction intact."""
    source = Path(review_file)
    if source.is_symlink():
        raise ValueError("需要一个已保存的教学规则 review.json")
    review_file = source.resolve()
    if (review_file.name != "review.json" or not review_file.is_file()
            or review_file.parent.parent.name != "reviews"):
        raise ValueError("需要一个已保存的教学规则 review.json")
    with file_lock(_teaching_lock_path(review_file)):
        return _withdraw_locked(review_file)


def _withdraw_locked(review_file: Path) -> Path:
    with review_file.open("rb") as stream:
        raw = stream.read(512 * 1024 + 1)
    if len(raw) > 512 * 1024:
        raise ValueError("规则文件过大")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise ValueError("教学规则文件损坏") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("rule"), dict):
        raise ValueError("教学规则文件损坏")
    reviewed = review_file.with_name("reviewed.csv")
    if reviewed.is_symlink() or not reviewed.is_file():
        raise ValueError("教学规则缺少人工复核版")
    _validate_withdrawal_receipt(payload, _digest(reviewed, lambda: False))
    if "teaching_scope" in payload and payload["teaching_scope"] != _scope(review_file):
        raise ValueError("请从原始复核目录撤回教学规则")
    marker = review_file.with_name("withdrawn.json")
    if marker.is_symlink() or (marker.exists() and not marker.is_file()):
        raise ValueError("撤回标记路径无效")
    if not marker.exists():
        atomic_write(marker, json.dumps({
            "version": 1, "withdrawn_at": utcnow(),
            "review_sha256": hashlib.sha256(raw).hexdigest(),
        }, ensure_ascii=False, indent=2).encode("utf-8"))
    return marker
