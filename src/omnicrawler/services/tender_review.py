"""Explicit review of linked French tender texts. Only confirmed snapshots are written."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..extraction.dila_eforms import DilaFormatGateError, parse_dila_notice
from ..extraction.french_tenders import parse_notice
from ..extraction.ted_eforms import parse_ted_notice
from ..security.paths import require_workspace_path
from .delivery_views import load_unique_json
from .document_facade import preview_revisions
from .revision_export import check_continuation, export_revision_bytes
from .revision_materials import _require_local, read_local_input


def _read(root: Path, hint: Any) -> bytes:
    if not isinstance(hint, str) or not hint or hint != hint.strip() or hint.startswith("~"):
        raise ValueError("须指定清单目录内的相对文件名")
    path = Path(hint)
    if path.drive or path.root or ".." in path.parts or ":" in hint:
        raise ValueError("请将材料放在清单目录内")
    _require_local(root / path)
    return read_local_input(require_workspace_path(path, root=root, what="公告材料"), 2 * 1024 * 1024)


def _rule(root: Path, spec: Any) -> dict[str, str]:
    if not isinstance(spec, dict):
        raise ValueError("请明确选择日期字段选择器或已比较的候选")
    if set(spec) == {"selector"} and isinstance(spec["selector"], str):
        return {"selector": spec["selector"], "origin": "manual"}
    if set(spec) != {"preview", "candidate_id"}:
        raise ValueError("须提供候选预览及唯一候选 ID")
    data = _read(root, spec["preview"])
    report = load_unique_json(data)
    if not isinstance(report, dict) or report.get("status") != "preview" or not isinstance(report.get("candidates"), list):
        raise ValueError("预览格式不符")
    rows = [row for row in report["candidates"] if isinstance(row, dict)
            and isinstance(row.get("candidate"), dict) and row["candidate"].get("candidate_id") == spec["candidate_id"]]
    if len(rows) != 1:
        raise ValueError("未能唯一定位所选候选")
    rule = rows[0]["candidate"]
    comparison = rows[0].get("comparison")
    if (not isinstance(comparison, dict) or comparison.get("improves_safely") is not True
            or rule.get("field") != "deadline" or rule.get("origin") != "llm" or rule.get("rule_type") != "css"
            or not isinstance(rule.get("new_rule"), str) or not isinstance(rule.get("old_rule"), str)):
        raise ValueError("只接受比较通过的 deadline CSS 候选")
    seed = f"deadline:css:{rule['old_rule']}:{rule['new_rule']}"
    if hashlib.sha256(seed.encode()).hexdigest()[:20] != spec["candidate_id"]:
        raise ValueError("预览编号与日期规则不一致")
    return {"selector": rule["new_rule"], "origin": "preview", "candidate_id": spec["candidate_id"],
            "preview_sha256": hashlib.sha256(data).hexdigest()}


def _revision(notice: dict[str, Any], parent: str | None) -> dict[str, Any]:
    return {
        "revision": notice["revision"], "parent": parent,
        "evidence": {"source": notice["source"], "sha256": notice["sha256"]},
        "writes": [{"key": [notice["procedure"], key], "values": {"wall_deadline": row["wall_deadline"]},
                    "locators": {"wall_deadline": row["locator"]}} for key, row in notice["lots"].items()],
    }


def _predecessor_issue(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    parent = before.get("parent")
    is_dila = "idweb" in before
    same_kind = is_dila == ("idweb" in after)
    same_web_parent = (
        not is_dila or (same_kind and before["idweb"] != after["idweb"]
                            and bool(before.get("parent_idweb"))
                            and before["parent_idweb"] == after.get("parent_idweb"))
    )
    if (same_kind and same_web_parent and parent and parent == after.get("parent")
            and before["procedure"] == after["procedure"] and before["revision"] != after["revision"]):
        return {
            "reason": "predecessor_mismatch",
            "recovery_action": "review_separate_branches",
            "detail": "两件公告声明同一前件。请分别核对原件、标段和已交付修订链。"
                      "只有经核可续接的更正才可单独重新预览；无法判定时保留旧交付，不拼接支线。",
        }
    return {
        "reason": "predecessor_mismatch",
        "recovery_action": "verify_predecessor",
        "detail": "请核对相邻公告的项目及前件版本；BOAMP XML 还须核对前件公告号。补齐或校正后重新预览。",
    }


def _issues(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    cumulative = "daily_all_context" in after
    if cumulative != ("daily_all_context" in before):
        return [{"reason": "dila_identity_mismatch"}]
    if cumulative:
        web_link = before.get("idweb") in after["wrapper_history"]
    elif after.get("standard_archive") and after.get("wrapper_history"):
        # Real cumulative BOAMP corrections keep ChangedNoticeIdentifier on the
        # original revision while listing every previous IDWEB in order. The parent
        # revision check below still must name the exact before revision.
        web_link = before.get("idweb") in after["wrapper_history"]
    else:
        web_link = after.get("parent_idweb") == before.get("idweb")
    ted_parent = ("idweb" in after and isinstance(after.get("parent"), str)
                  and re.fullmatch(r"[0-9]{6}-[0-9]{4}", after["parent"]) is not None)
    ted_revision_parent = (after.get("source_format") == before.get("source_format") == "ted_eforms"
                           and isinstance(after.get("parent"), str)
                           and after["parent"] == before.get("publication_number"))
    if (after["procedure"] != before["procedure"]
            or not (after.get("parent") == before["revision"] or ted_parent or ted_revision_parent)
            or not web_link or ("idweb" in after) != ("idweb" in before)):
        return [_predecessor_issue(before, after)]
    if cumulative:
        citations = before["history_citations"]
        next_citations = after["history_citations"]
        if (not before["published"] < after["published"]
                or not datetime.fromisoformat(before["notice_issued"]) < datetime.fromisoformat(after["notice_issued"])
                or before["reference_type_context"] != after["reference_type_context"]
                or set(after["wrapper_history"]) != {*before["wrapper_history"], before["idweb"]}
                or len(next_citations) != len(citations) + 1 or next_citations[:-1] != citations
                or next_citations[-1]["idweb"] != before["idweb"]
                or next_citations[-1]["published"] != before["published"]):
            return [{"reason": "dila_wrapper_history_mismatch"}]
    old, new = before["lots"], after["lots"]
    if old.keys() != new.keys():
        return [{"reason": "incomplete_coverage", "missing": sorted(old.keys() - new.keys()),
                 "unexpected": sorted(new.keys() - old.keys())}]
    if after.get("source_format") == before.get("source_format") == "ted_eforms":
        for key in old:
            identity_field = "internal_sha256" if old[key].get("internal_sha256") is not None else "title_sha256"
            if old[key].get(identity_field) is None or old[key].get(identity_field) != new[key].get(identity_field):
                return [{"reason": "ted_identity_mismatch"}]
    if cumulative and (before["daily_all_context"] != after["daily_all_context"] or any(
            old[k]["nondeadline_context"] != new[k]["nondeadline_context"] for k in old)):
        return [{"reason": "dila_nondeadline_context_changed"}]
    if "idweb" in after:
        identity = ("business_number", "internal_sha256", "title_sha256", "lot_context")
        if (before["published"] > after["published"] or before.get("daily_context") != after.get("daily_context")
                or before.get("technical_context") != after.get("technical_context")
                or ("single_issue" in before) != ("single_issue" in after)
                or any(old[k].get(f) != new[k].get(f) for k in old for f in identity)):
            return [{"reason": "dila_identity_mismatch"}]
    changed = {key for key in old if old[key]["wall_deadline"] != new[key]["wall_deadline"]}
    if "single_issue" in after:
        claim = after["claims"][0]
        key = claim["declared_lots"][0]
        if (claim["previous_deadline"] != old[key]["wall_deadline"]
                or claim["previous_question_mention"] != before["contrasts"][0]["raw"]
                or after["single_issue"][:10] < before["single_issue"][:10]):
            return [{"reason": "dila_previous_values_mismatch"}]
    if "daily_context" in after:
        opening_label = "Date d’ouverture des plis"
        old_opening = {r["lot"]: r["wall_deadline"] for r in before["contrasts"]
                       if r.get("label") == opening_label}
        new_opening = {r["lot"]: r["wall_deadline"] for r in after["contrasts"]
                       if r.get("label") == opening_label}
        if old_opening or new_opening:
            if (set(old_opening) != set(old) or set(new_opening) != set(old)
                    or changed != {k for k in old if new_opening[k] != old_opening[k]}
                    or any(new_opening[k] < old_opening[k] for k in changed)):
                return [{"reason": "dila_opening_conflict"}]
    if "idweb" in after and any(new[k]["wall_deadline"] < old[k]["wall_deadline"] for k in changed):
        return [{"reason": "dila_extension_contradicted"}]
    # Distinct structural changes can each declare part of the correction. A statement
    # explicitly limiting the whole notice must still agree on its own, before selection.
    structural = {key for c in after["claims"] if c.get("section_locator") for key in c.get("declared_lots", [])}
    issues = []
    for claim in after["claims"]:
        if claim.get("non_lot_scope") is True:
            if claim.get("deadline_claim") and not changed:
                issues.append({"reason": "deadline_claim_conflicts_with_table",
                               "changed_lots": [], "expected_lots": sorted(after["lots"]), **claim})
            continue
        if claim.get("deadline_claim") is False:
            continue
        expected = structural if claim.get("section_locator") else set(claim.get("declared_lots", []))
        if claim.get("scope_unresolved"):
            issues.append({"reason": "deadline_scope_unresolved", **claim})
        elif not changed or (expected and expected != changed):
            issues.append({"reason": "deadline_claim_conflicts_with_table",
                           "changed_lots": sorted(changed), "expected_lots": sorted(expected), **claim})
    return issues


def _consistent_internal_ids(notices: list[dict[str, Any]]) -> bool:
    """Missing evidence stays missing. Present identifiers must be one-to-one across the whole chain."""
    forward: dict[str, str] = {}
    reverse: dict[str, str] = {}
    for notice in notices:
        for key, row in notice["lots"].items():
            value = row.get("internal_id")
            if value is not None and (forward.setdefault(key, value) != value or reverse.setdefault(value, key) != key):
                return False
    return True


def review_deadline_update_case(case: dict[str, Any]) -> dict[str, Any]:
    """Apply the explicit same-chain selected-lot deadline rule to one proposed case.

    This is a local, side-effect-free reviewer for AI-generated negative cases. It
    changes nothing and never treats an unfetched page as an empty result."""
    def result(verdict: str, *reasons: str) -> dict[str, Any]:
        return {"verdict": verdict, "changed_fields": ["deadline"] if verdict == "apply" else [],
                "reasons": list(reasons)}

    if case.get("fetched") is not True:
        return result("unfetched", "fetch_failed")
    rows = case.get("row_count")
    if type(rows) is not int or rows < 0:
        return result("review", "row_count_unknown")
    if rows == 0:
        return result("review", "legal_empty")
    if case.get("buyer_match") is not True:
        return result("reject", "buyer_mismatch")
    if case.get("place_match") is not True:
        return result("reject", "same_name_other_place")
    if case.get("reference_match") is not True or case.get("predecessor_verified") is not True:
        return result("reject", "old_or_unlinked_notice")
    if case.get("cancelled") is not False:
        return result("reject", "revoked")
    changed = case.get("changed_lots")
    selected = case.get("selected_lot")
    if (not isinstance(changed, list) or any(not isinstance(item, str) or not item for item in changed)
            or not isinstance(selected, str) or not selected):
        return result("review", "scope_unknown")
    if changed != [selected]:
        return result("reject", "other_lot_changed_or_mislabelled")
    before, after = case.get("deadline_before"), case.get("deadline_after")
    offset = re.compile(r"(?:Z|[+-][0-9]{2}:?[0-9]{2})$")
    if not isinstance(before, str) or not isinstance(after, str) or not offset.search(before) or not offset.search(after):
        return result("review", "offset_or_date_unknown")
    try:
        left, right = datetime.fromisoformat(before.replace("Z", "+00:00")), datetime.fromisoformat(after.replace("Z", "+00:00"))
    except ValueError:
        return result("review", "invalid_date")
    if not left.tzinfo or not right.tzinfo:
        return result("review", "offset_unknown")
    if left == right:
        return result("review", "no_change")
    return result("apply")


def _prepare(path: Path) -> tuple[dict[str, Any], bytes, dict[str, str]]:
    raw = read_local_input(path, 128 * 1024)
    config = load_unique_json(raw)
    root = path.parent.resolve()
    if (not isinstance(config, dict) or set(config) - {"notices", "rule", "lots"}
            or not isinstance(config.get("notices"), list) or not 2 <= len(config["notices"]) <= 32):
        raise ValueError("须按时间顺序提供 2–32 件公告及字段规则")
    rule = _rule(root, config.get("rule"))
    selected_lots = config.get("lots")
    cumulative_opt_in = (isinstance(selected_lots, list) and bool(selected_lots)
                         and all(isinstance(key, str) and bool(key) for key in selected_lots)
                         and len(selected_lots) == len(set(selected_lots)))
    notices: list[dict[str, Any]] = []
    files: dict[str, str] = {}
    issues: list[dict[str, Any]] = []
    offsets: dict[str, set[str]] = {}
    cumulative_version_highwater: dict[str, int] = {}
    unknown = []
    total = 0
    for i, item in enumerate(config["notices"]):
        if not isinstance(item, dict) or set(item) != {"file", "source"} or not isinstance(item["source"], str):
            raise ValueError("公告项须包含 file、source")
        url = urlsplit(item["source"])
        if url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment:
            raise ValueError("请提供不含凭据、查询和片段的公开 HTTPS 来源标识")
        try:
            data = _read(root, item["file"])
            total += len(data)
            if total > 16 * 1024 * 1024:
                raise ValueError("公告累计超过 16 MiB")
            suffix = Path(item["file"]).suffix.lower()
            if suffix == ".xml":
                if (url.hostname or "").lower() == "ted.europa.eu":
                    notice = parse_ted_notice(data, rule["selector"], item["source"])
                else:
                    notice = parse_dila_notice(data, rule["selector"], item["source"],
                                               allow_cumulative_day=cumulative_opt_in)
                notice["file"] = item["file"]
            else:
                notice = parse_notice(data, rule["selector"], html_source=suffix in {".htm", ".html"})
        except DilaFormatGateError as exc:
            issues.append({"notice_index": i, "reason": "dila_format_not_supported",
                           "format_gate": exc.gate, "detail": str(exc)})
            break
        except (FileNotFoundError, ValueError) as exc:
            issues.append({"notice_index": i, "reason": "material_unavailable", "detail": str(exc)})
            break
        notice.update(source=item["source"], sha256=hashlib.sha256(data).hexdigest())
        rid = notice["revision"]
        if rid in files:
            issues.append({"notice_index": i, "reason": "duplicate_revision"})
        if "daily_all_context" in notice:
            if not notices:
                # The out-of-input predecessor is not independently verified.
                # Its stated revision can impose a rejection floor, never grant acceptance.
                parent_uid, parent_version = notice["parent"].rsplit("-", 1)
                cumulative_version_highwater[parent_uid] = int(parent_version)
            uid, version = rid.rsplit("-", 1)
            current_version = int(version)
            if current_version <= cumulative_version_highwater.get(uid, -1):
                issues.append({"notice_index": i, "reason": "dila_notice_version_not_increasing"})
            else:
                cumulative_version_highwater[uid] = current_version
        if notices:
            issues.extend({"notice_index": i, **issue} for issue in _issues(notices[-1], notice))
        for lot, row in notice["lots"].items():
            if row["offset"] == "unknown":
                unknown.append({"revision": rid, "lot": lot})
            else:
                offsets.setdefault(lot, set()).add(row["offset"])
        files[rid] = item["file"]
        notices.append(notice)
    for key, zones in offsets.items():
        if len(zones) > 1:
            issues.append({"reason": "inconsistent_offsets", "lot": key})
    result: dict[str, Any] = {"status": "needs_review", "issues": issues, "notices": notices,
                              "rule": rule, "unknown_offsets": unknown, "clock": "wall_time_only",
                              "source_identity_authenticated": False, "published": False}
    if issues:
        return result, b"", files
    first = notices[0]
    if "single_issue" in first and "parent" in first:
        issues.append({"reason": "dila_unverified_previous_values"})
        return result, b"", files
    if "technical_context" in first and not _consistent_internal_ids(notices):
        issues.append({"reason": "dila_identity_mismatch"})
        return result, b"", files
    web_ids = [n["idweb"] for n in notices if "idweb" in n]
    if len(web_ids) != len(set(web_ids)):
        issues.append({"reason": "duplicate_idweb"})
        return result, b"", files
    if (first.get("parent") in files or first.get("parent_idweb") in web_ids
            or set(first.get("wrapper_history", ())).intersection(web_ids)):
        result["issues"].append({"reason": "cyclic_predecessor"})
        return result, b"", files
    selection: dict[str, Any] = {"fields": ["wall_deadline"]}
    if "lots" in config:
        keys = config["lots"]
        if (not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k in first["lots"] for k in keys)
                or len(set(keys)) != len(keys)):
            raise ValueError("所选标段须唯一且存在于基线")
        selection["keys"] = [[first["procedure"], k] for k in keys]
    by_idweb = {n["idweb"]: n["revision"] for n in notices if "idweb" in n}
    by_publication = {n["publication_number"]: n["revision"]
                      for n in notices if n.get("publication_number")}
    revisions = []
    for i, notice in enumerate(notices):
        if i == 0:
            parent = None
        else:
            parent = by_idweb.get(notice.get("parent_idweb"))
            if parent is None:
                for history_web in notice.get("wrapper_history", ()):
                    if history_web in by_idweb:
                        parent = by_idweb[history_web]
                        break
            if parent is None:
                parent = notice.get("parent")
            if parent in by_publication:
                parent = by_publication[parent]
        revisions.append(_revision(notice, parent))
    bundle = {"schema_version": 1, "base_revision": first["revision"], "selection": selection,
              "revisions": revisions}
    encoded = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode()
    if len(encoded) > 2 * 1024 * 1024:
        raise ValueError("生成的修订包超过 2 MiB，请缩小范围")
    projection = preview_revisions(bundle)
    if projection["status"] != "ready_for_review":
        raise ValueError("修订链不完整")
    changes = projection["changes"]
    result.update(status="ready_for_review" if changes else "no_selected_changes",
                  change_counts=projection["change_counts"], changes=changes,
                  affected_lots=sorted({row["key"][1] for row in changes}),
                  baseline_predecessor=first.get("parent"), input_sha256=hashlib.sha256(encoded).hexdigest())
    result["recipe_sha256"] = hashlib.sha256(raw).hexdigest()
    return result, encoded, files


def review_tenders(
    path: Path, *, confirm: str | None = None, output: Path | None = None, with_baseline: bool = False,
    previous_input: Path | None = None, previous_sha256: str | None = None,
) -> dict[str, Any]:
    """Review once, then re-read and compare all inputs at explicit confirmation."""
    report, data, files = _prepare(path)
    if (previous_input is None) != (previous_sha256 is None):
        raise ValueError("续接需同时提供上次清单与成品摘要")
    previous = None
    if previous_input is not None and previous_sha256 is not None and data:
        prior, previous, _ = _prepare(previous_input)
        if not previous or prior["rule"] != report["rule"]:
            raise ValueError("上次公告材料不完整或规则变化，请重新审核")
        bundle = load_unique_json(data)
        current = {"reviewed_chain": [n["revision"] for n in report["notices"]],
                   "selection": bundle["selection"], "changes": report["changes"]}
        continuation = check_continuation(previous, previous_sha256, bundle, current, preview=True)
        report["continuation"] = continuation
        count = continuation["new_changes"]
        report["pending_changes"] = report["changes"][-count:] if count else []
        report["affected_lots"] = sorted({c["key"][1] for c in report["pending_changes"]})
        if not count:
            report["status"] = "no_selected_changes"
    if report["status"] == "ready_for_review":
        report["confirm_sha256"] = hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest()
    if output is None and confirm is None and not with_baseline:
        return report
    if not with_baseline or output is None or not confirm or confirm != report.get("confirm_sha256"):
        first_issue: dict[str, Any] | None = report["issues"][0] if report["issues"] else None
        if first_issue is not None and first_issue.get("reason") == "predecessor_mismatch":
            index = first_issue["notice_index"]
            raise ValueError(f"清单第 {index}、{index + 1} 件不能相连。{first_issue['detail']}")
        raise ValueError("须确认相同预览摘要、完整基线及新输出路径，待审核或无变化时禁止写出")
    receipt = export_revision_bytes(data, files, path.parent.resolve(), report["input_sha256"], output,
                                    previous=previous, previous_sha256=previous_sha256)
    return {**receipt, "confirm_sha256": confirm, "rule": report["rule"], "affected_lots": report["affected_lots"]}
