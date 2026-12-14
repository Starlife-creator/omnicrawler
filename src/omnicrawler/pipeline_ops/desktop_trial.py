"""Keep a live desktop selection distinct from the comparison history and ordinary runs."""
from __future__ import annotations

import hashlib
import re
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..core.config import AppConfig, load_config

_FORMATS = ("jsonl", "csv", "xlsx", "parquet", "duckdb")
_SWITCHES = (*(("outputs", name) for name in _FORMATS), ("updates", "enabled"),
             ("updates", "revisit_completed"), ("incremental", "skip_unchanged"))
_MAX_SNAPSHOT = 16 * 1024 * 1024
_MISMATCH = "桌面任务或试跑回执已变化，请重新试跑"


def _flags(config: AppConfig) -> tuple[bool, ...]:
    switches: list[bool] = []
    for section, name in _SWITCHES:
        value = config.section(section).get(name)
        if type(value) is not bool:
            raise ValueError(_MISMATCH)
        switches.append(value)
    return tuple(switches)


@dataclass(frozen=True, slots=True)
class DesktopTrial:
    """Identity from the current sample callback, never read from candidate history."""

    run_id: str
    plan_hash: str
    acceptance_sha256: str
    switches: tuple[bool, ...]
    snapshot_sha256: str = ""

    def __post_init__(self) -> None:
        digests = (self.plan_hash, self.acceptance_sha256)
        if (not isinstance(self.run_id, str) or not re.fullmatch("[0-9a-f]{32}", self.run_id)
                or not all(isinstance(s, str) and re.fullmatch("[0-9a-f]{64}", s) for s in digests)
                or len(self.switches) != len(_SWITCHES) or not all(type(v) is bool for v in self.switches)):
            raise ValueError(_MISMATCH)

    @classmethod
    def observed(cls, config: AppConfig, result: dict[str, Any]) -> DesktopTrial:
        sample = result.get("sample")
        marker = result.get("candidate_receipt")
        if (result.get("ok") is not True or not isinstance(sample, dict) or sample.get("accepted") is not True
                or not isinstance(marker, dict) or sample.get("run_id") != marker.get("run_id")
                or result.get("plan_hash") != marker.get("plan_hash") or sample.get("decision") != marker.get("decision")
                or sample.get("decision") not in ("matched", "confirmed_empty")):
            raise ValueError(_MISMATCH)
        return cls(marker.get("run_id", ""), marker.get("plan_hash", ""), marker.get("acceptance_sha256", ""),
                   _flags(config))

    @classmethod
    def from_session(cls, row: Any) -> DesktopTrial:
        if (not isinstance(row, dict)
                or set(row) != {"run_id", "plan_hash", "acceptance_sha256", "switches", "snapshot_sha256"}
                or not isinstance(row["switches"], list) or not isinstance(row["snapshot_sha256"], str)
                or not re.fullmatch("[0-9a-f]{64}", row["snapshot_sha256"])):
            raise ValueError(_MISMATCH)
        return cls(**{**row, "switches": tuple(row["switches"])})

    def load(self, path: Path) -> AppConfig:
        # The workspace check and the Worker each verify their own single read before parsing it.
        if not path.is_file() or path.is_symlink():
            raise ValueError(_MISMATCH)
        with path.open("rb") as stream:
            data = stream.read(_MAX_SNAPSHOT + 1)
        if len(data) > _MAX_SNAPSHOT or hashlib.sha256(data).hexdigest() != self.snapshot_sha256:
            raise ValueError(_MISMATCH)
        return load_config(path, yaml_text=data.decode("utf-8"))

    def verify(self, config: AppConfig, plan_hash: str, *, exact_required: bool) -> str:
        from .plan_compiler import compile_task_plan
        from .task_ir import TaskIR
        from .trial import require_matching_trial

        current = _flags(config)
        scope = "exact"
        checked = config
        # Select a declared compatibility case before checking any proof. There is no fallback.
        if current != self.switches:
            if exact_required:
                raise ValueError(_MISMATCH)
            old_enabled, old_revisit, _ = self.switches[-3:]
            enabled, revisit, skip = current[-3:]
            if current[-3:] != self.switches[-3:]:
                # The monitor checkbox changes enabled and revisit together. It may also
                # synchronize skip_unchanged, but toggling incremental alone isn't a monitor edit.
                if (old_enabled != old_revisit or enabled != revisit or enabled == old_enabled
                        or (skip != self.switches[-1] and skip != enabled)):
                    raise ValueError(_MISMATCH)
                scope = "monitor"
            else:
                scope = "delivery"
            checked = replace(config, raw=deepcopy(config.raw))
            for (section, name), value in zip(_SWITCHES, self.switches, strict=True):
                checked.raw[section][name] = value
            plan_hash = compile_task_plan(TaskIR.from_config(checked.raw)).plan_hash
        if plan_hash != self.plan_hash:
            raise ValueError(_MISMATCH)
        require_matching_trial(checked, plan_hash, witnessed=(self.run_id, self.acceptance_sha256))
        return scope
