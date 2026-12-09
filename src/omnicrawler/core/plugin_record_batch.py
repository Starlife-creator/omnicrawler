"""V1, inline-only: bind a signed producer's records to the current host input."""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from typing import Any

from .models import ExtractedRecord, FetchResult, ProjectedRecordRequest

_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
MAX_ROWS = 500
MAX_BYTES = 1_048_576
IDENTITY_FIELD = "plugin_record_key"


def valid_dataset(value: Any) -> bool:
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def batch_selection(extract: dict[str, Any]) -> tuple[str, str] | None:
    if "plugin_batch" not in extract:
        return None
    spec = extract["plugin_batch"]
    if (not isinstance(spec, dict) or set(spec) != {"version", "producer", "dataset"}
            or type(spec["version"]) is not int or spec["version"] != 1
            or not valid_dataset(spec["producer"]) or not valid_dataset(spec["dataset"])
            or extract.get("mode") != spec["producer"] or extract.get("parser") or extract.get("extractor")):
        raise ValueError("extract.plugin_batch 必须选择与 mode 相同的 processor、有效数据集和整数版本 1")
    return spec["producer"], spec["dataset"]


@dataclass(frozen=True, slots=True)
class BatchProducer:
    plugin_id: str
    version: str
    entry_sha256: str
    datasets: tuple[str, ...]


@dataclass(slots=True)
class PreparedBatch:
    request: ProjectedRecordRequest
    records: list[ExtractedRecord]
    proof: dict[str, str]
    record_type: str

    def bind_accepted(self, records: list[ExtractedRecord]) -> ProjectedRecordRequest:
        # Host transforms may filter rows, but may not invent an accepted
        # source, type or slot. Do not restore deliberately redacted metadata.
        valid = set(self.request.record_keys)
        keys = []
        for row in records:
            key = row.data.get(IDENTITY_FIELD)
            if (not isinstance(key, str) or key not in valid or row.source_url != self.request.url
                    or row.record_type != self.record_type or row.evidence.get("plugin_batch") != {**self.proof, "slot": key}):
                raise ValueError("E_CONTRACT: projected record lineage changed")
            keys.append(key)
        return ProjectedRecordRequest(self.request.url, _fingerprint_pin=self.request.fingerprint,
                                      source_key=self.request.source_key, record_keys=tuple(keys))


def _wire(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _domain(value: Any, depth: int = 0) -> None:
    if depth > 12:
        raise ValueError("E_CONTRACT: record_batch nesting limit")
    if isinstance(value, dict):
        for key, nested in value.items():
            if not isinstance(key, str) or len(key) > 256:
                raise ValueError("E_CONTRACT: invalid record_batch field")
            _domain(nested, depth + 1)
    elif isinstance(value, list):
        for nested in value:
            _domain(nested, depth + 1)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("E_CONTRACT: invalid record_batch number")
    elif value is not None and not isinstance(value, (str, int, bool)):
        raise ValueError("E_CONTRACT: invalid record_batch value")


def decode_batch(response: Any, producer: BatchProducer, dataset: str, result: FetchResult, run_id: str) -> PreparedBatch:
    if not isinstance(response, dict) or set(response) != {"record_batch"}:
        raise ValueError("E_CONTRACT: selected record_batch requires exactly one output channel")
    batch = response["record_batch"]
    if (not isinstance(batch, dict) or set(batch) != {"version", "dataset", "rows"}
            or type(batch["version"]) is not int or batch["version"] != 1 or batch["dataset"] != dataset
            or not isinstance(batch["rows"], list) or len(batch["rows"]) > MAX_ROWS):
        raise ValueError("E_CONTRACT: invalid record_batch envelope or row limit")
    _domain(batch)
    try:
        if len(_wire(batch)) > MAX_BYTES:
            raise ValueError("E_CONTRACT: record_batch byte limit")
    except (UnicodeError, OverflowError, RecursionError):
        raise ValueError("E_CONTRACT: invalid record_batch encoding") from None
    fp, digest = result.request.fingerprint, result.content_hash
    base = hashlib.sha256(_wire(["plugin-batch-v1", producer.plugin_id, dataset, fp, digest])).hexdigest()
    source = "urn:omnicrawler:input:" + fp
    proof = {"producer": producer.plugin_id, "version": producer.version, "entry_sha256": producer.entry_sha256,
             "dataset": dataset, "request_fingerprint": fp, "input_sha256": digest, "run_id": run_id}
    record_type = "plugin." + producer.plugin_id + "." + dataset
    unique: dict[str, bytes] = {}
    records = []
    for row in batch["rows"]:
        if not isinstance(row, dict) or set(row) != {"key", "data"}:
            raise ValueError("E_CONTRACT: invalid record_batch row")
        key, data = row["key"], row["data"]
        if (not isinstance(key, str) or not key or len(key.encode()) > 128 or not key.isprintable()
                or not isinstance(data, dict) or IDENTITY_FIELD in data):
            raise ValueError("E_CONTRACT: invalid record_batch key or data")
        slot = hashlib.sha256(_wire([base, key])).hexdigest()
        payload = _wire(data)
        if slot in unique:
            if unique[slot] != payload:
                raise ValueError("E_CONTRACT: record_batch duplicate key has conflicting contents")
            continue
        unique[slot] = payload
        records.append(ExtractedRecord(source, record_type, {**data, IDENTITY_FIELD: slot},
                                       {"plugin_batch": {**proof, "slot": slot}}))
    request = ProjectedRecordRequest(source, _fingerprint_pin=fp, source_key="plugin-v1:" + base,
                                     record_keys=tuple(unique))
    return PreparedBatch(request, records, proof, record_type)
