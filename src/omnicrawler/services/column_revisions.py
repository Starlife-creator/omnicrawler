"""Explicit acceptance of a single archived JSON cell; never rewrite records or deliveries."""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.archived_source import PageMarkdownError
from ..core.config import AppConfig, load_config
from ..core.database_lease import database_lease
from ..core.utils import utcnow
from ..pipeline._reprocess_source import latest_source_archives
from ..quality.delivery_privacy import DeliveryPrivacy, delivery_privacy
from ..security.redaction import is_sensitive_query_name
from ..state.migrations import SCHEMA_VERSION
from ..state.schema import COLUMN_REVISION_DDL
from . import delivery_bundle
from .column_preview import (
    _PRIVACY,
    _BlockedError,
    _checked_preview,
    _column_snapshot,
    _digest,
    _private,
    _protect_aliases,
    _scalar,
    _version,
)
from .delivery_views import field_names
from .page_markdown_delivery import _Snapshot

_HEX = re.compile(r"[0-9a-f]{64}")
_FAILURES = (OSError, sqlite3.Error, ValueError, TypeError, LookupError, AttributeError, RuntimeError, OverflowError)


def _receipt(
    db: sqlite3.Connection, run_id: str, record_id: str, *, field: str | None = None, revision: str | None = None,
) -> dict[str, Any] | None:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='column_revisions'").fetchone():
        return None  # v2 before the additive migration; looking is never a reason to migrate.
    row = db.execute(
        "SELECT * FROM column_revisions WHERE run_id=? AND record_id=? AND "
        "((field_name=? AND ? IS NULL) OR (revision_id=? AND ? IS NULL))",
        (run_id, record_id, field, revision, revision, field),
    ).fetchone()
    if row is None:
        return None
    decision = dict(row)
    digest = decision.pop("revision_id")
    if digest != _digest(["column-revision-v1", decision]):
        raise _BlockedError("修订回执摘要不一致")
    return {"revision_id": digest, **decision}


def _cell(
    db: sqlite3.Connection, config: AppConfig, run_id: str, record_id: str, field: str, json_path: str, *,
    readback: bool,
) -> dict[str, Any]:
    report = _checked_preview(db, config, run_id, record_id, field, json_path, readback=readback)
    selected = [row for row in report["candidates"] if row["record_id"] == record_id]
    if len(selected) != 1:
        raise _BlockedError("原记录不是唯一的预演候选")
    return dict(selected[0])


def _result(status: str, receipt: dict[str, Any]) -> dict[str, Any]:
    return {"status": status, "revision_id": receipt["revision_id"], "cell_sha256": receipt["cell_sha256"],
            "published": False}


def _check(
    db: sqlite3.Connection, config: AppConfig, run_id: str, record_id: str, field: str,
    json_path: str, token: str, reason_sha256: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    current = _receipt(db, run_id, record_id, field=field)
    candidate = _cell(db, config, run_id, record_id, field, json_path, readback=current is not None)
    if current is not None:
        if (current["token"] == token and current["json_path"] == json_path
                and current["reason_sha256"] == reason_sha256 and current["cell_sha256"] == candidate["cell_sha256"]):
            return current, candidate
        raise _BlockedError("该记录的这一列已有确认修订，不可覆盖")
    if candidate["confirm_token"] != token:
        raise _BlockedError("确认标记与当前记录、原件或规则不匹配，请重新预演")
    return None, candidate


def accept_column(
    config: AppConfig, *, run_id: str, record_id: str, field: str, json_path: str, confirm: str, reason: str,
) -> dict[str, Any]:
    """Acknowledge one explicit decision. Never trust caller-provided values or open a new workspace."""
    try:
        if not _HEX.fullmatch(confirm):
            raise _BlockedError("需明确提供一格的预演标记")
        if (not reason.strip() or not re.fullmatch(r"[\w ，；。！？、（）()-]{1,160}", reason)
                or _PRIVACY.sensitive_key(reason) or re.search(r"(?i)\b(?:bearer|password|token|secret)\b", reason)):
            raise _BlockedError("确认原因必须为不含敏感信息的简短文本（最多 160 字）")
        request = (run_id, record_id, field, json_path, confirm, _digest(reason))
        database = config.workspace.resolve() / "state.sqlite3"
        with _column_snapshot(config) as reader:
            before = database.stat()
            existing, _ = _check(reader, config, *request)
        if existing is not None:
            return _result("already_accepted", existing)

        # No file locks, SQLite sidecars or schema writes until the explicit request
        # has passed the read-only checks. Never create a DB if the old one disappears.
        with database_lease(database), closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            if (database.resolve(strict=True) != database
                    or db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION):
                raise _BlockedError("工作区数据库已变化或版本不符")
            now = database.stat()
            if (before.st_dev, before.st_ino) != (now.st_dev, now.st_ino):
                raise _BlockedError("工作区数据库已被替换")
            existing, candidate = _check(db, config, *request)
            if existing is not None:
                return _result("already_accepted", existing)
            # Any failed insert rolls back the additive migration too. This immutable
            # row IS the decision log; no raw values, URLs, reviewer text or credentials.
            for ddl in COLUMN_REVISION_DDL:
                db.execute(ddl)
            decision = {
                "run_id": run_id, "record_id": record_id, "field_name": field, "json_path": json_path,
                "base_sha256": candidate["base_sha256"], "cell_sha256": candidate["cell_sha256"],
                "token": confirm, "reason_sha256": request[-1], "accepted_at": utcnow(),
            }
            decision["revision_id"] = _digest(["column-revision-v1", decision])
            db.execute(
                "INSERT INTO column_revisions(revision_id,run_id,record_id,field_name,json_path,base_sha256,"
                "cell_sha256,token,reason_sha256,accepted_at) VALUES (:revision_id,:run_id,:record_id,:field_name,"
                ":json_path,:base_sha256,:cell_sha256,:token,:reason_sha256,:accepted_at)", decision,
            )
            if _receipt(db, run_id, record_id, field=field) != decision:
                raise _BlockedError("修订回执写入校验失败")
        return _result("accepted", decision)
    except _BlockedError as exc:
        reason = str(exc)
    except PageMarkdownError as exc:
        reason = str(exc)
    except _FAILURES:
        reason = "无法核实原件、记录或修订回执；没有应用修订"
    return {"status": "blocked", "published": False, "reason": reason}


def show_column(config: AppConfig, *, run_id: str, record_id: str, revision: str) -> dict[str, Any]:
    """Rehydrate only from still-matching material, without extending its retention."""
    try:
        with _column_snapshot(config) as db:
            receipt = _receipt(db, run_id, record_id, revision=revision)
            if receipt is None:
                raise _BlockedError("找不到指定记录的修订")
            field = receipt["field_name"]
            try:
                item = _cell(db, config, run_id, record_id, field, receipt["json_path"], readback=True)
            except PageMarkdownError as exc:
                return {**_result("expired", receipt), "reason": str(exc)}
            except _FAILURES:
                return _result("expired", receipt)
            if item["cell_sha256"] != receipt["cell_sha256"]:
                return _result("expired", receipt)
            return {**_result("accepted", receipt), "run_id": run_id, "record_id": record_id, "field": field,
                    "base_changed_unrelated": item["base_sha256"] != receipt["base_sha256"],
                    **{name: item[name] for name in ("before_present", "before", "after_present", "after") if name in item}}
    except _FAILURES:
        return {"status": "blocked", "published": False, "reason": "原运行、记录与修订未能匹配"}


@dataclass(frozen=True)
class _ShareRow:
    projected: tuple[dict[str, Any], bytes]
    policy: DeliveryPrivacy
    redactions: Counter[str]
    run: dict[str, str]
    source_version: tuple[int, ...]
    database_version: tuple[int, ...]
    base_sha256: str
    base_changed_unrelated: bool


def _share_row(
    config: AppConfig, run_id: str, record_id: str, revision: str, names: tuple[str, ...],
) -> _ShareRow:
    policy = delivery_privacy(config, sharing=True)
    if not policy.enabled:
        raise _BlockedError("请先启用分享脱敏策略")
    with _column_snapshot(config) as db:
        from ..pipeline.ordered_sse import require_nonordered_row_delivery

        require_nonordered_row_delivery(db, run_id)
        receipt = _receipt(db, run_id, record_id, revision=revision)
        if receipt is None:
            raise _BlockedError("指定记录没有此确认修订")
        field = receipt["field_name"]
        keys = config.section("updates").get("identity_fields") or []
        if field not in names or any(name != field and name not in keys for name in names):
            raise _BlockedError("须明选修订列，且仅可附带明确的业务主键")
        if any(not re.fullmatch(r"[\w .-]{1,128}", name) or _private(name) or is_sensitive_query_name(name)
               for name in names):
            raise _BlockedError("不可分享敏感或不规范的字段名")
        cell = _cell(db, config, run_id, record_id, field, receipt["json_path"], readback=True)
        if cell["cell_sha256"] != receipt["cell_sha256"]:
            raise _BlockedError("原件或修订已失效")
        # _cell verified this one local archive, its digest and every selected key's evidence.
        source, = latest_source_archives(_Snapshot(db), run_id, record_sources_only=True, record_id=record_id)
        path = Path(source["raw_path"])
        if path.resolve(strict=True) != path:
            raise _BlockedError("归档路径已变化")
        raw, proof, status, summary = db.execute(
            "SELECT r.data_json,r.evidence_json,u.status,u.summary_json FROM records r JOIN runs u USING(run_id) "
            "WHERE r.run_id=? AND r.record_id=? AND "
            "length(CAST(r.data_json AS BLOB))+length(CAST(r.evidence_json AS BLOB))<=?",
            (run_id, record_id, delivery_bundle._MAX_SOURCE_ROW_BYTES),
        ).fetchone()
        data, evidence = delivery_bundle._row(raw), delivery_bundle._row(proof)
        data[field] = cell["after"]
        counts: Counter[str] = Counter()
        selection = tuple((name,) for name in names)
        projected = delivery_bundle._projected_row(data, evidence, selection, policy, counts)
        selected = projected[0]
        if set(selected) != set(names) or _digest(selected[field]) != _digest(data[field]):
            raise _BlockedError("分享规则会移除所选字段或改变已确认的新值")
        for name in names:
            if name != field:
                # Only the exact key we just transformed is exempt from its own rule.
                # Sibling aliases and ancestor / descendant rules still apply.
                masked = policy.rules.get((name,)) in {"label", "mask", "alias"} and selected[name] != data[name]
                _protect_aliases(config, config.section("extract")["fields"], evidence[name]["path"],
                                 direct_field=name if masked else None)
            value = _scalar(name, selected)
            if isinstance(value, str) and re.search(r"(?i)://|(?:^|\s)(?:[a-z]:[\\/]|/|\\\\|file:)", value):
                raise _BlockedError("不分享来源地址或本机路径")
        return _ShareRow(projected, policy, counts, delivery_bundle._run_receipt(status, run_id, summary),
                         _version(path.stat()), _version((config.workspace / "state.sqlite3").stat()),
                         cell["base_sha256"], cell["base_sha256"] != receipt["base_sha256"])


def share_column(
    config: AppConfig, target: Path, *, run_id: str, record_id: str, revision: str, fields: list[str],
) -> dict[str, Any]:
    """Separately deliver one accepted value. Local reconciliation is not recipient authentication."""
    try:
        if target.suffix.lower() != ".zip" or target.exists() or target.is_symlink():
            raise _BlockedError("请指定一个新的 ZIP 文件，不可覆盖原交付")
        names = tuple(field_names(fields))
        request = (run_id, record_id, revision, names)
        row = _share_row(config, *request)
        with delivery_bundle._new_delivery_target(target) as (temporary, stream):
            manifest = delivery_bundle._write_delivery(
                stream, [row.projected], tuple((name,) for name in names), "omnicrawler-delivery-v3",
                row.run, row.policy, row.redactions,
            )
            stream.seek(0)
            digest = hashlib.sha256()
            while chunk := stream.read(256 * 1024):
                digest.update(chunk)
            archive_sha256 = digest.hexdigest()
            owned = os.fstat(stream.fileno())
            stream.close()
            check = delivery_bundle.verify_bundle(temporary)
            resource = manifest["resources"][0]
            if (not check["ok"] or check["resource"] != resource or check["run"] != row.run
                    or check["privacy"] != manifest["privacy"] or resource["rows"] != 1):
                raise _BlockedError("单行交付未通过复验")
            if row != _share_row(load_config(config.path), *request):
                raise _BlockedError("发布前原件、原记录或分享策略已变化")
            if temporary.resolve(strict=True) != temporary or not os.path.samestat(owned, temporary.stat()):
                raise _BlockedError("交付暂存已被替换")
            with temporary.open("rb") as checked:
                if (not os.path.samestat(owned, os.fstat(checked.fileno()))
                        or hashlib.file_digest(checked, "sha256").hexdigest() != archive_sha256):
                    raise _BlockedError("交付暂存复核失败")
        return {"revision_id": revision, "archive_sha256": archive_sha256, "records_sha256": resource["sha256"],
                "fields": list(names), "rows": 1, "base_changed_unrelated": row.base_changed_unrelated,
                "authenticity_verified": False}
    except _BlockedError:
        raise
    except _FAILURES:
        raise ValueError("无法核实原记录、归档、分享策略或独立交付；未发布修订") from None
