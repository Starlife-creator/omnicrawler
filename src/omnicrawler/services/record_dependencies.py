"""Read-only, rebuildable dependency edges from persisted delivery evidence."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from ..core.run_state import SUCCESS_RUN_STATES
from ..quality.delivery_privacy import KINDS, DeliveryPrivacy
from ..security.redaction import redact_log_text

_PRIVACY = DeliveryPrivacy(enabled=True, kinds=frozenset(KINDS))
_INDEX_STAGE = "dependency_index"
_INDEX_KEY = "graph_v1"
# This graph is a derived rebuildable checkpoint. Above this size the full
# per-record/edge graph is deliberately not materialized by the post-run hook.
_MAX_DEPENDENCY_INDEX_RECORDS = 50_000


def _index_digest(edges: list[dict[str, Any]], graph: dict[str, Any], missing: list[dict[str, str]],
                  unresolved: list[dict[str, str]] | None = None) -> str:
    encoded = json.dumps({"edges": edges, "dependency_graph": graph, "missing": missing,
                          "unresolved_relations": unresolved or []}, sort_keys=True,
                         ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _dependency_graph(run_id: str, edges: list[dict[str, Any]], delivered: bool,
                      artifacts: list[dict[str, Any]] | None = None, *,
                      projections: list[dict[str, Any]] | None = None,
                      revisions: list[dict[str, Any]] | None = None,
                      record_fingerprints: dict[str, str] | None = None,
                      dedup_fields: tuple[str, ...] = (),
                      record_values: dict[str, dict[str, Any]] | None = None,
                      retractions: list[dict[str, Any]] | None = None,
                      privacy: DeliveryPrivacy | None = None) -> dict[str, Any]:
    """Canonical typed nodes/edges derived from delivered observation links."""
    nodes: dict[str, dict[str, Any]] = {}
    links: list[dict[str, Any]] = []
    manual_fields = {
        (str(edge.get("record_id")), str(field))
        for edge in edges if isinstance(edge, dict)
        for field in (edge.get("manual_fields") or ())
    }

    def node(node_id: str, kind: str, **extra: Any) -> None:
        nodes[node_id] = {"id": node_id, "kind": kind, **extra}

    def link(kind: str, source: str, target: str, *, basis: str) -> None:
        item = {"kind": kind, "from": source, "to": target, "basis": basis}
        if item not in links:
            links.append(item)

    for edge in edges:
        record_id = str(edge["record_id"])
        record_node = f"record:{run_id}:{record_id}"
        node(record_node, "record", record_id=record_id, record_type=edge.get("record_type"))
        raw_origin = edge.get("from")
        origin: dict[str, Any] = raw_origin if isinstance(raw_origin, dict) else {}
        origin_encoded = json.dumps(origin, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
        source_node = "source:" + hashlib.sha256(origin_encoded.encode("utf-8")).hexdigest()[:24]
        node(source_node, "source", basis=origin.get("basis"), source=origin.get("source"),
             version_sha256=origin.get("version_sha256"))
        link("record_from_source", source_node, record_node, basis=str(origin.get("basis") or "unknown"))
        rule_sha = origin.get("rule_sha256")
        if not isinstance(rule_sha, str) or not rule_sha:
            # A projected record has no field extractor rule; the signed producer
            # bytes are the rule-like input identity that can change its rows.
            if origin.get("basis") == "producer_input":
                rule_sha = origin.get("producer_sha256")
        if isinstance(rule_sha, str) and rule_sha:
            rule_node = "rule:" + rule_sha
            node(rule_node, "rule", sha256=rule_sha)
            # Downstream impact flows from the rule identity to the observed inputs;
            # a changed source must not mark unrelated records that used the same rule.
            link("source_observed_with_rule", rule_node, source_node, basis="field_rule_sha256")
        field_hashes = edge.get("field_sha256")
        for field in sorted(field_hashes if isinstance(field_hashes, dict) else {}):
            field_node = f"field:{run_id}:{record_id}:{field}"
            extra = {"manual": True} if (record_id, field) in manual_fields else {}
            node(field_node, "field", record_id=record_id, field=field, **extra)
            link("field_belongs_to_record", field_node, record_node, basis="field_coordinates")
            if isinstance(rule_sha, str) and rule_sha:
                link("field_from_rule", rule_node, field_node, basis="field_rule_sha256")
    for rec_id, values in (record_values or {}).items():
        for dedup_field in dedup_fields:
            if dedup_field not in values:
                continue
            value = values.get(dedup_field)
            value_sha = hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                                     separators=(",", ":"), default=str).encode("utf-8")).hexdigest()
            key_node = f"dedup_key:{run_id}:{dedup_field}:{value_sha[:24]}"
            node(key_node, "dedup_key", field=dedup_field, value_sha256=value_sha)
            field_node = f"field:{run_id}:{rec_id}:{dedup_field}"
            extra = {"manual": True} if (str(rec_id), dedup_field) in manual_fields else {}
            node(field_node, "field", record_id=rec_id, field=dedup_field, **extra)
            record_node = f"record:{run_id}:{rec_id}"
            node(record_node, "record", record_id=rec_id, record_type=None)
            link("dedup_key_uses_field", field_node, key_node, basis="configured_deduplicate_by")
            link("record_member_of_dedup_key", record_node, key_node, basis="configured_deduplicate_by")
            link("dedup_key_contains_record", key_node, record_node, basis="configured_deduplicate_by")
    policy = privacy if privacy is not None else _PRIVACY
    for artifact in artifacts or []:
        sha = artifact.get("sha256")
        if not isinstance(sha, str) or not sha:
            continue
        artifact_node = "attachment:" + sha
        node(artifact_node, "attachment", sha256=sha, size_bytes=artifact.get("size_bytes"),
             content_type=artifact.get("content_type"), source_url=_safe_url(artifact.get("source_url"), policy))
        fingerprint = artifact.get("request_fingerprint")
        if isinstance(fingerprint, str) and fingerprint:
            for rec_id, rec_fp in (record_fingerprints or {}).items():
                if rec_fp == fingerprint:
                    link("attachment_for_record_request", artifact_node, f"record:{run_id}:{rec_id}",
                         basis="matching_request_fingerprint")
    projection_nodes: list[str] = []
    for row in projections or []:
        key = row.get("idempotency_key")
        raw_payload = row.get("payload_json")
        try:
            payload = json.loads(raw_payload) if isinstance(raw_payload, str) else {}
        except (TypeError, ValueError):
            payload = {}
        record_ids = payload.get("record_ids") if isinstance(payload, dict) else None
        if not isinstance(key, str) or not key or not isinstance(record_ids, list):
            continue
        projection_id = "projection:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        members = sorted({str(item) for item in record_ids if isinstance(item, str)})
        node(projection_id, "projection", source_key_sha256=hashlib.sha256(key.encode("utf-8")).hexdigest(),
             member_count=len(members),
             producer_sha256=payload.get("producer_sha256") if isinstance(payload, dict) else None,
             request_fingerprint=payload.get("request_fingerprint") if isinstance(payload, dict) else None)
        projection_nodes.append(projection_id)
        for member in members:
            member_node = f"record:{run_id}:{member}"
            node(member_node, "record", record_id=member, record_type=None)
            link("projection_member", member_node, projection_id, basis="projected_records_receipt")
            # An aggregate/output value can change when any member changes; keep
            # the whole member set reachable from the group, not only the hit row.
            link("projection_contains_member", projection_id, member_node,
                 basis="projected_records_receipt")
    for revision in revisions or []:
        rev_id = revision.get("revision_id")
        rev_record_id = revision.get("record_id")
        rev_field_name = revision.get("field_name")
        if not all(isinstance(value, str) and value for value in (rev_id, rev_record_id, rev_field_name)):
            continue
        revision_node = "revision:" + str(rev_id)
        field_node = f"field:{run_id}:{rev_record_id}:{rev_field_name}"
        node(revision_node, "revision", revision_id=rev_id, record_id=rev_record_id,
             field_name=rev_field_name, json_path=revision.get("json_path"),
             base_sha256=revision.get("base_sha256"), cell_sha256=revision.get("cell_sha256"),
             accepted_at=revision.get("accepted_at"))
        node(field_node, "field", record_id=rev_record_id, field=rev_field_name)
        link("revision_revises_field", revision_node, field_node, basis="column_revision_receipt")
    retraction_nodes: list[str] = []
    for item in retractions or []:
        key = item.get("idempotency_key")
        raw_payload = item.get("payload_json")
        try:
            payload = json.loads(raw_payload) if isinstance(raw_payload, str) else {}
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(key, str) or not key:
            continue
        retraction_id = "retraction:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        identity = payload.get("identity") if isinstance(payload, dict) else None
        node(retraction_id, "retraction",
             record_type=payload.get("record_type") if isinstance(payload, dict) else None,
             identity_sha256=(hashlib.sha256(str(identity).encode("utf-8")).hexdigest()
                              if isinstance(identity, str) else None),
             source_url=_safe_url(payload.get("source_url"), policy) if isinstance(payload, dict) else "",
             before_run=payload.get("before_run") if isinstance(payload, dict) else None)
        retraction_nodes.append(retraction_id)
    if delivered:
        delivery_node = f"delivery:{run_id}"
        node(delivery_node, "delivery", run_id=run_id)
        for record_id in sorted({str(edge["record_id"]) for edge in edges}):
            link("record_delivered", f"record:{run_id}:{record_id}", delivery_node, basis="default_export_receipt")
        for attachment_node in sorted(key for key, item in nodes.items() if item["kind"] == "attachment"):
            link("attachment_in_delivery", attachment_node, delivery_node, basis="artifact_run_receipt")
        for projection_node in sorted(projection_nodes):
            link("projection_in_delivery", projection_node, delivery_node, basis="projected_records_receipt")
        for retraction_node in sorted(retraction_nodes):
            link("retraction_in_delivery", retraction_node, delivery_node, basis="record_deletion_tombstone")
    return {"nodes": [nodes[key] for key in sorted(nodes)],
            "edges": sorted(links, key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False))}


def _modeled_plugin_batch(config: Any) -> bool:
    """Whether a narrow inline record-batch shape has a closed dependency model.

    The host calls a signed processor on selected local bytes and accepts only its
    verified batch slots. In this shape the record identity is the batch slot, not
    the configured field extractor, and the archived input can be replayed without
    refetching. Anything outside this exact shape stays on the full fallback."""
    if config is None:
        return False
    extract = config.section("extract")
    if not isinstance(extract, dict) or "plugin_batch" not in extract:
        return False
    try:
        from ..core.plugin_record_batch import batch_selection
        selection = batch_selection(extract)
    except (TypeError, ValueError, KeyError):
        return False
    if selection is None:
        return False
    producer, _dataset = selection
    if getattr(config, "source_kind", None) != "file":
        return False
    source = config.section("source")
    if not isinstance(source.get("local_files"), list) or not source["local_files"]:
        return False
    if config.section("incremental").get("skip_unchanged") is not False:
        return False
    if any(extract.get(key) for key in ("parser", "extractor", "embedded_json", "json_columnar",
                                          "enrich", "scene", "processor_options",
                                          "parser_options", "extractor_options")):
        return False
    plugins = config.section("plugins")
    if set(plugins.get("enabled_market_plugins") or []) != {producer}:
        return False
    if plugins.get("approved_permissions") or plugins.get("workspace_paths") or plugins.get("hook_options"):
        return False
    if plugins.get("paths") and any(str(item).rstrip("/") not in ("plugins", "plugins_installed")
                                      for item in plugins["paths"]):
        return False
    grants = plugins.get("permission_grants") or {}
    if not isinstance(grants, dict) or set(grants) - {producer}:
        return False
    if config.section("download").get("enabled") or config.section("updates").get("enabled"):
        return False
    raw = getattr(config, "raw", {})
    if isinstance(raw, dict) and any(key in raw and raw[key] for key in
                                     ("transform", "transformers", "postprocess", "aggregation", "aggregate")):
        return False
    processors = config.section("processors")
    if isinstance(processors, dict) and any(
            isinstance(value, dict) and value.get("enabled") for value in processors.values()):
        return False
    return True


def _capability_gaps(config: Any) -> list[dict[str, str]]:
    gaps: list[dict[str, str]] = []
    if config is None:
        return [{"reason": "config_capabilities_unverified"}]
    extract = config.section("extract")
    modeled_batch = _modeled_plugin_batch(config)
    dedup = extract.get("deduplicate_by") or []
    fields = extract.get("fields")
    if dedup and not (isinstance(dedup, list) and len(dedup) == 1 and isinstance(fields, dict)
                      and all(isinstance(name, str) and name in fields for name in dedup)):
        gaps.append({"reason": "deduplication_not_modeled"})
    if isinstance(fields, dict) and fields and not dedup and not modeled_batch:
        # Without a single identity field, re-extracted records lose stable ids and
        # occurrence receipts cannot be bound; never treat the old graph as complete.
        gaps.append({"reason": "stable_record_identity_not_modeled"})
    if extract.get("enrich"):
        gaps.append({"reason": "enrichment_not_modeled"})
    if config.section("download").get("enabled"):
        gaps.append({"reason": "downloaded_attachment_consumption_not_modeled"})
    updates = config.section("updates")
    if updates.get("enabled") or updates.get("notifications", {}).get("include_removed"):
        gaps.append({"reason": "update_or_retraction_semantics_not_modeled"})
    if any(extract.get(key) for key in ("parser", "extractor", "embedded_json", "json_columnar")) or (
            extract.get("plugin_batch") and not modeled_batch):
        gaps.append({"reason": "extract_processors_not_modeled"})
    raw = getattr(config, "raw", {})
    if isinstance(raw, dict):
        if any(key in raw and raw[key] for key in ("transform", "transformers", "postprocess", "aggregation", "aggregate")):
            gaps.append({"reason": "aggregate_or_postprocess_not_modeled"})
        processors = config.section("processors")
        if isinstance(processors, dict) and any(
                isinstance(value, dict) and value.get("enabled") for value in processors.values()):
            gaps.append({"reason": "configured_processors_not_modeled"})
        plugins = config.section("plugins")
        plugin_paths = plugins.get("paths") or []
        extra_paths = [item for item in plugin_paths if item not in ("plugins/", "plugins_installed/")]
        if not modeled_batch and (plugins.get("enabled_market_plugins") or plugins.get("workspace_paths") or extra_paths
                or plugins.get("approved_permissions") or plugins.get("permission_grants")
                or plugins.get("trust_public_key") or plugins.get("hook_options")):
            gaps.append({"reason": "plugin_batch_dependencies_not_modeled"})
    return gaps


def persist_dependency_index(workspace: Path, run_id: str, *, privacy: DeliveryPrivacy | None = None, config: Any = None) -> dict[str, Any]:
    """Persist the current rebuildable graph as a derived checkpoint (never a source of truth)."""
    from ..state import StateStore

    with StateStore(workspace / "state.sqlite3") as state:
        record_count = int(state.conn.execute(
            "SELECT COUNT(*) FROM records WHERE run_id=?", (run_id,),
        ).fetchone()[0])
        if record_count >= _MAX_DEPENDENCY_INDEX_RECORDS:
            payload = {
                "version": 1, "run_id": run_id, "status": "skipped_large",
                "record_count": record_count, "requires_full_recompute": True,
                "reason": "record_limit_exceeded", "record_limit": _MAX_DEPENDENCY_INDEX_RECORDS,
            }
            state.save_checkpoint(run_id, _INDEX_STAGE, _INDEX_KEY, payload, status="skipped")
            return {"run_id": run_id, "index_sha256": None, "status": "skipped_large",
                    "requires_full_recompute": True}

    report = record_dependency_report(workspace, run_id, privacy=privacy, config=config)
    digest = _index_digest(report["edges"], report["dependency_graph"], report["missing"],
                           report.get("unresolved_relations"))
    # graph includes run-scoped artifacts rebuilt by record_dependency_report
    payload = {"version": 1, "run_id": run_id, "task_key": report["task_key"],
               "status": report["status"], "edges": report["edges"],
               "dependency_graph": report["dependency_graph"], "missing": report["missing"],
               "unresolved_relations": report.get("unresolved_relations", []),
               "requires_full_recompute": report["requires_full_recompute"], "index_sha256": digest}
    with StateStore(workspace / "state.sqlite3") as state:
        state.save_checkpoint(run_id, _INDEX_STAGE, _INDEX_KEY, payload)
    return {"run_id": run_id, "index_sha256": digest, "status": report["status"],
            "requires_full_recompute": report["requires_full_recompute"]}


def _safe_url(value: object, policy: DeliveryPrivacy) -> str:
    return str(policy.sanitize(redact_log_text(str(value or ""))))


def dependency_impact(report: dict[str, Any], changed_nodes: list[str] | tuple[str, ...]) -> dict[str, Any]:
    """Return downstream dependency closure for changed graph nodes (no execution)."""
    raw_graph = report.get("dependency_graph")
    graph: dict[str, Any] = raw_graph if isinstance(raw_graph, dict) else {}
    raw_nodes = graph.get("nodes")
    nodes = {str(item.get("id")): item for item in (raw_nodes if isinstance(raw_nodes, list) else []) if isinstance(item, dict)}
    adjacency: dict[str, set[str]] = {}
    raw_edges = graph.get("edges")
    for edge in (raw_edges if isinstance(raw_edges, list) else []):
        if isinstance(edge, dict):
            adjacency.setdefault(str(edge.get("from")), set()).add(str(edge.get("to")))
    unknown = [node for node in changed_nodes if node not in nodes]
    remaining = list(changed_nodes)
    visited: set[str] = set()
    while remaining:
        current = remaining.pop()
        if current in visited:
            continue
        visited.add(current)
        remaining.extend(adjacency.get(current, ()))
    impacted_records = sorted(str(nodes[node].get("record_id")) for node in visited
                              if node in nodes and nodes[node].get("kind") in {"record", "field"})
    impacted_fields = sorted(node for node in visited if node in nodes and nodes[node].get("kind") == "field")
    full = bool(unknown or report.get("missing") or report.get("requires_full_recompute"))
    return {"changed_nodes": list(changed_nodes), "unknown_changed_nodes": unknown,
            "impacted_nodes": sorted(visited), "impacted_records": sorted(set(impacted_records)),
            "impacted_fields": impacted_fields, "requires_full_recompute": full,
            "authorization_checked": False,
            "recompute_scope": report.get("recompute_scope") if full else None}


def record_dependency_report(
    workspace: Path, run_id: str, *, privacy: DeliveryPrivacy | None = None, config: Any = None,
) -> dict[str, Any]:
    """Rebuild observation-to-delivery edges without writing an index.

    delivery.status == "published" means a successful default export commit
    exists. For those reports delivery.current_verified is the strict rolling
    readback (verified_rolling_delivery): current files still match a terminal
    succeeded receipt. It is false for replaced, corrupt or missing files and
    for partial_success runs because strict readback accepts only succeeded;
    status == "complete" describes dependency-edge completeness, not current
    readability. This report uses separate read-only connections, not one
    transaction snapshot, and active WAL may touch the SQLite shm sidecar.
    """
    from .occurrence_lineage import read_record_occurrences
    from .workspace_databases import stable_readonly_sqlite_uri

    policy = privacy if privacy is not None else _PRIVACY
    path = workspace / "state.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise FileNotFoundError("state.sqlite3")
    with closing(sqlite3.connect(stable_readonly_sqlite_uri(path), uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        run = db.execute("SELECT status, finished_at FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run is None:
            raise ValueError("运行不存在")
        identity = db.execute("SELECT task_key FROM run_identities WHERE run_id=?", (run_id,)).fetchone()
        task_key = str(identity["task_key"]) if identity is not None else None
        rows = [dict(row) for row in db.execute(
            "SELECT record_id, source_url, record_type, data_json, request_fingerprint FROM records WHERE run_id=? "
            "ORDER BY created_at, record_id", (run_id,),
        )]
        commit = db.execute(
            "SELECT status, result_json FROM export_commits WHERE run_id=? AND idempotency_key=? "
            "AND exporter='default'", (run_id, run_id + ":export:default"),
        ).fetchone()
        persisted = db.execute(
            "SELECT status, payload_json FROM stage_checkpoints WHERE run_id=? AND stage=? AND idempotency_key=?",
            (run_id, _INDEX_STAGE, _INDEX_KEY),
        ).fetchone()
        artifacts = [dict(row) for row in db.execute(
            "SELECT sha256, source_url, content_type, size_bytes, request_fingerprint FROM run_artifacts WHERE run_id=? ORDER BY sha256, id",
            (run_id,),
        )]
        projection_rows = [dict(row) for row in db.execute(
            "SELECT idempotency_key, payload_json FROM stage_checkpoints "
            "WHERE run_id=? AND stage='projected_records' AND status='succeeded' ORDER BY idempotency_key",
            (run_id,),
        )]
        revisions = [dict(row) for row in db.execute(
            "SELECT revision_id, record_id, field_name, json_path, base_sha256, cell_sha256, accepted_at "
            "FROM column_revisions WHERE run_id=? ORDER BY accepted_at, revision_id",
            (run_id,),
        )]
        retractions = [dict(row) for row in db.execute(
            "SELECT idempotency_key, payload_json FROM stage_checkpoints "
            "WHERE run_id=? AND stage='record_deletion' AND status='succeeded' ORDER BY idempotency_key",
            (run_id,),
        )]
        delivery: dict[str, Any] = {"status": "not_published", "run_id": run_id}
        if commit is not None and commit["status"] == "succeeded":
            try:
                result = json.loads(commit["result_json"])
                files = result.get("files") if isinstance(result, dict) else None
                keys = sorted(str(key) for key in files) if isinstance(files, dict) else []
            except (TypeError, ValueError):
                keys = []
            delivery = {"status": "published", "run_id": run_id, "file_keys": keys}
        delivered = bool(
            delivery["status"] == "published" and run["status"] in SUCCESS_RUN_STATES and run["finished_at"]
        )
        omitted_reason = None if delivered else "no_finished_successful_default_delivery"

    if delivery["status"] == "published":
        from .verified_delivery import verified_rolling_delivery
        delivery["current_verified"] = bool(verified_rolling_delivery(workspace, run_id))

    records: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    unverified: list[dict[str, str]] = []
    for row in rows:
        trace = read_record_occurrences(workspace, run_id, row["record_id"])
        observations = trace.get("observations", []) if trace.get("status") == "verified" else []
        manual_fields = sorted(trace.get("manual_fields") or []) if observations else []
        source_url = _safe_url(row["source_url"], policy)
        record_summary = {
            "record_id": row["record_id"],
            "source_url": source_url,
            "record_type": row["record_type"],
            "stored_data_sha256": hashlib.sha256(str(row["data_json"]).encode("utf-8")).hexdigest(),
            "observation_count": len(observations),
            "distinct_sources": int(trace.get("distinct_sources", 0)) if observations else 0,
            "status": "verified" if observations else "unverified",
        }
        if manual_fields:
            record_summary["manual_fields"] = manual_fields
        records.append(record_summary)
        if not observations:
            unverified.append({"record_id": row["record_id"], "reason": "no_verified_source_observation"})
            continue
        if not delivered:
            continue
        for observation in observations:
            source: dict[str, Any] = {
                "basis": observation.get("basis"),
                "source": observation.get("source"),
                "version_sha256": observation.get("version_sha256"),
            }
            for key in ("response_id", "event_id", "scope", "item", "item_path", "slot", "producer",
                        "producer_version", "dataset", "source_key", "producer_sha256", "rule_sha256"):
                if key in observation:
                    source[key] = observation[key]
            edge: dict[str, Any] = {
                "kind": "delivered_record_from_observation",
                "run_id": run_id,
                "record_id": row["record_id"],
                "source_url": source_url,
                "record_type": row["record_type"],
                "field_names": sorted(observation.get("field_sha256", {})),
                "field_sha256": observation.get("field_sha256", {}),
                "from": source,
            }
            if isinstance(observation.get("fields"), dict):
                edge["field_coordinates"] = observation["fields"]
            if "delivery_disposition" in observation:
                edge["delivery_disposition"] = observation["delivery_disposition"]
            if "observation_disposition" in observation:
                edge["observation_disposition"] = observation["observation_disposition"]
            observed_manual = sorted(set(manual_fields) & set(observation.get("field_sha256", {})))
            if observed_manual:
                edge["manual_fields"] = observed_manual
            edges.append(edge)

    missing = unverified if delivered else []
    unresolved_relations: list[dict[str, str]] = []
    unresolved_relations.extend(_capability_gaps(config))
    known_record_ids = {str(row["record_id"]) for row in rows}
    known_fingerprints = {str(row["request_fingerprint"]) for row in rows if isinstance(row.get("request_fingerprint"), str)}
    for artifact in artifacts:
        fingerprint = artifact.get("request_fingerprint")
        if not isinstance(fingerprint, str) or fingerprint not in known_fingerprints:
            unresolved_relations.append({"reason": "attachment_without_matching_record_request",
                                         "sha256": str(artifact.get("sha256") or "")})
    for row in projection_rows:
        raw_projection = row.get("payload_json")
        try:
            payload = json.loads(raw_projection) if isinstance(raw_projection, str) else {}
        except (TypeError, ValueError):
            payload = {}
        members = payload.get("record_ids") if isinstance(payload, dict) else None
        if not isinstance(members, list):
            unresolved_relations.append({"reason": "projection_receipt_without_member_list",
                                         "source_key_sha256": hashlib.sha256(str(row.get("idempotency_key") or "").encode()).hexdigest()[:24]})
        else:
            for member in members:
                if isinstance(member, str) and member not in known_record_ids:
                    unresolved_relations.append({"reason": "projection_member_without_record", "record_id": member})
    for revision in revisions:
        if str(revision.get("record_id") or "") not in known_record_ids:
            unresolved_relations.append({"reason": "revision_without_record",
                                         "revision_id": str(revision.get("revision_id") or "")})
    scope = ({"task_key": task_key} if task_key is not None else {"run_id": run_id})
    needs_full = bool(missing or unresolved_relations)
    recompute_scope = {**scope, "authorization_checked": False} if needs_full else None
    status = "not_delivered" if not delivered else ("incomplete" if needs_full else "complete")
    record_fingerprints = {str(row["record_id"]): str(row["request_fingerprint"])
                           for row in rows if isinstance(row.get("request_fingerprint"), str)}
    dedup_fields: tuple[str, ...] = ()
    if config is not None:
        raw_dedup = config.section("extract").get("deduplicate_by")
        raw_fields = config.section("extract").get("fields")
        if (isinstance(raw_dedup, list) and len(raw_dedup) == 1 and isinstance(raw_fields, dict)
                and all(isinstance(name, str) and name in raw_fields for name in raw_dedup)):
            dedup_fields = tuple(raw_dedup)
    record_values: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            parsed = json.loads(row.get("data_json") or "{}")
        except (TypeError, ValueError):
            parsed = {}
        if isinstance(parsed, dict):
            record_values[str(row["record_id"])] = parsed
    dependency_graph = _dependency_graph(run_id, edges, delivered, artifacts,
                                           projections=projection_rows, revisions=revisions,
                                           record_fingerprints=record_fingerprints,
                                           dedup_fields=dedup_fields, record_values=record_values,
                                           retractions=retractions, privacy=policy)
    rebuilt_digest = _index_digest(edges, dependency_graph, missing, unresolved_relations)
    stored_digest = None
    stored_status = None
    payload_digest = None
    if persisted is not None:
        stored_status = persisted["status"]
        try:
            raw_index = json.loads(persisted["payload_json"])
            if isinstance(raw_index, dict) and isinstance(raw_index.get("index_sha256"), str):
                stored_digest = raw_index["index_sha256"]
                stored_edges = raw_index.get("edges")
                stored_graph = raw_index.get("dependency_graph")
                stored_missing = raw_index.get("missing")
                stored_unresolved = raw_index.get("unresolved_relations")
                if (isinstance(stored_edges, list) and isinstance(stored_graph, dict)
                        and isinstance(stored_missing, list) and isinstance(stored_unresolved, list)):
                    payload_digest = _index_digest(stored_edges, stored_graph, stored_missing, stored_unresolved)
        except (TypeError, ValueError):
            stored_digest = None
    index_report = {"rebuilt_sha256": rebuilt_digest, "persisted_sha256": stored_digest,
                    "payload_digest_valid": bool(stored_digest is not None and payload_digest == stored_digest),
                    "persisted_status": stored_status,
                    "matches_rebuild": payload_digest == stored_digest and stored_digest == rebuilt_digest}
    return {
        "version": 1,
        "dependency_index": index_report,
        "run_id": run_id,
        "run_status": run["status"],
        "task_key": task_key,
        "scope_basis": "run_identities.task_key",
        "authorization_checked": False,
        "delivery": delivery,
        "edges_omitted_reason": omitted_reason,
        "status": status,
        "records": records,
        "unverified_records": unverified,
        "edges": edges,
        "dependency_graph": dependency_graph,
        "missing": missing,
        "unresolved_relations": unresolved_relations,
        "requires_full_recompute": needs_full,
        "recompute_scope": recompute_scope,
    }
