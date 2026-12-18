"""Delay publishing a verified built-in primary while isolated required consumers run.

Only host-generated and receipted default products are ever read or published.
The user's files and supplemental exporters' side effects are not a transaction.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.file_lock import file_lock
from ..core.utils import json_text
from ..quality.delivery_privacy import DeliveryPrivacy
from ..security.paths import require_workspace_path
from ..state import StateStore


def _matches(file: Path, receipt: dict[str, Any]) -> bool:
    if not file.is_file() or file.resolve() != file or file.stat().st_size != receipt.get("size"):
        return False
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == receipt.get("sha256")


def _receipt_names(output: Path, result: Mapping[str, Any], receipts: object) -> dict[str, dict] | None:
    files = result.get("files")
    if not isinstance(files, dict) or not isinstance(receipts, dict) or not isinstance(files.get("summary"), str):
        return None
    summary = Path(files["summary"])
    base = summary.parent
    if summary.name != "summary.json" or not base.is_relative_to(output):
        return None
    # A prior generation may live at the original canonical location or in our run-specific directory.
    if base != output and not (base.parent == output / "delivery-attempts" and base.name.startswith("required-")):
        return None
    paths = {}
    expected_keys = set()
    for value in files.values():
        if not isinstance(value, str):
            return None
        supplied = Path(value)
        path = require_workspace_path(supplied, root=base, what="default delivery product")
        if path != supplied:
            return None
        key = path.relative_to(output).as_posix()
        receipt = receipts.get(key)
        if not isinstance(receipt, dict) or not isinstance(receipt.get("sha256"), str):
            return None
        paths[path.relative_to(base).as_posix()] = receipt
        expected_keys.add(key)
    return paths if expected_keys == set(receipts) else None


def _prior(state: StateStore, root: Path, current_run: str, privacy: DeliveryPrivacy):
    summary = root / "summary.json"
    if summary.resolve() != summary or not summary.is_file():
        return None
    try:
        with summary.open(encoding="utf-8") as stream:
            published = json.load(stream)
    except (UnicodeError, ValueError):
        return None
    old = published.get("run_id") if isinstance(published, dict) else None
    if not isinstance(old, str) or not old or old == current_run:
        return None
    rows = state.rows("SELECT status,summary_json FROM runs WHERE run_id=?", (old,))
    if not rows or rows[0]["status"] != "succeeded":
        return None
    try:
        history = json.loads(rows[0]["summary_json"])
    except (ValueError, TypeError):
        return None
    delivery = history.get("export") if isinstance(history, dict) else None
    if not isinstance(delivery, dict):
        return None
    if delivery.get("plugin_exporters") and "delivery_outcome" not in delivery:
        return None  # Historic multi-export results without required/optional completion evidence.
    if "delivery_outcome" in delivery:
        outcome = delivery["delivery_outcome"]
        if not isinstance(outcome, dict) or outcome.get("primary") != "default" or outcome.get("status") != "succeeded":
            return None
        entries = outcome.get("exporters")
        if not isinstance(entries, dict) or "default" not in entries:
            return None
        for name, entry in entries.items():
            if (not isinstance(entry, dict) or entry.get("status") != "succeeded"
                    or state.export_receipt_status(f"{old}:export:{name}") != "succeeded"):
                return None
    key = f"{old}:export:default"
    commit, check = state.export_commit(key), state.checkpoint(old, "export_input", key)
    if not commit or commit["status"] != "succeeded" or not check or check["status"] != "succeeded":
        return None
    result = commit["result"]
    if not isinstance(result, dict) or result.get("run_id") != old or delivery.get("files") != result.get("files"):
        return None
    previous_policy = result.get("privacy")
    if privacy.enabled:
        if not isinstance(previous_policy, dict) or previous_policy.get("policy_sha256") != privacy.fingerprint():
            return None
    elif previous_policy is not None:
        return None
    expected = _receipt_names(root, result, check["payload"].get("output_receipts"))
    if not expected or not all(_matches(root / name, receipt) for name, receipt in expected.items()):
        return None
    return old, expected


@dataclass(frozen=True)
class DeferredPrimary:
    workspace: Path
    output: Path
    destination: Path
    run_id: str
    previous_run_id: str
    previous_receipts: dict[str, dict]

    def write_default(self, config, state: StateStore) -> dict[str, Any]:
        """Only this exact built-in primary can write a receipted, private generation."""
        from .exporters import _observed_export

        return _observed_export(config, state, self.run_id, destination=self.destination)

    def _promotion_receipt(
        self, state: StateStore, result: dict[str, Any],
    ) -> tuple[str, dict[str, dict]]:
        key = f"{self.run_id}:export:default"
        commit, check = state.export_commit(key), state.checkpoint(self.run_id, "export_input", key)
        files = result.get("files")
        if (not commit or commit["status"] != "succeeded" or commit["run_id"] != self.run_id
                or commit["exporter"] != "default" or result.get("run_id") != self.run_id
                or json_text(commit["result"]) != json_text(result)
                or not check or check["status"] != "succeeded" or not isinstance(check["payload"], dict)
                or not isinstance(files, dict) or files.get("summary") != str(self.destination / "summary.json")):
            raise ValueError("未确认本次主交付回执，未替换上一份交付")
        proof = check["payload"]
        fingerprint = proof.get("fingerprint")
        expected = _receipt_names(self.output, result, proof.get("output_receipts"))
        if (not isinstance(fingerprint, str) or len(fingerprint) != 64
                or any(char not in "0123456789abcdef" for char in fingerprint) or not expected):
            raise ValueError("本次主交付缺少完整输入及文件回执，未替换上一份交付")
        return json_text((commit, check)), expected

    def promote(self, state: StateStore, result: dict[str, Any]) -> list[str]:
        """Publish copies after all required supplements accept; leave independent run evidence intact."""
        from .exporters import _DeliveryRecoveryError, _preserve_previous_delivery, _publish_delivery

        lock = require_workspace_path(self.workspace / ".export-delivery.lock", root=self.workspace)
        with file_lock(lock, busy_message="同一工作区正在交付，请稍后重试"):
            basis, expected = self._promotion_receipt(state, result)
            if not all(_matches(self.output / name, receipt) for name, receipt in self.previous_receipts.items()):
                raise ValueError("上一份交付在运行中已变更，未覆盖；本次主交付保留在独立目录")
            if any((self.output / name).exists() for name in expected.keys() - self.previous_receipts.keys()):
                raise ValueError("目标位置存在不属于上一份交付的文件，未覆盖")
            stage = Path(tempfile.mkdtemp(prefix=".promote-primary-", dir=self.output))
            keep = False
            try:
                for name, receipt in expected.items():
                    source = require_workspace_path(self.destination / name, root=self.destination)
                    if source != self.destination / name:
                        raise ValueError("本次主交付位置已变更")
                    target = stage / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                    if not _matches(target, receipt):
                        raise ValueError("本次主交付在运行中已变更，未替换上一份交付")
                previous = [] if result.get("records") else _preserve_previous_delivery(
                    self.output, stage, result["files"], self.run_id,
                )
                names = [Path(name) for name in [*previous, *expected] if name != "summary.json"]
                if self._promotion_receipt(state, result)[0] != basis:
                    raise ValueError("本次主交付回执在暂存期间已变化，未替换上一份交付")
                _publish_delivery(self.output, stage, [*names, Path("summary.json")])
                return previous
            except _DeliveryRecoveryError:
                keep = True  # The existing publication primitive gave the operator the recovery directory.
                raise
            finally:
                if not keep:
                    shutil.rmtree(stage)


def guard_configured_primary(config, state: StateStore, registry, run_id: str, names: list[str],
                             optional: set[str], *, retry: bool, force: bool,
                             privacy: DeliveryPrivacy) -> DeferredPrimary | None:
    """Only change publication timing for consumers proven not to read public default files."""
    if retry or not names or names[0] != "default" or not any(n not in optional for n in names[1:]):
        return None
    from ..plugins.plugin_router import RUNTIME_BACKEND_LEGACY_IN_PROCESS, resolve_runtime_backend
    from ..plugins.plugin_subprocess_adapter import SubprocessExporterAdapter
    from .exporters import export_all

    if registry.exporters.get("default") is not export_all:
        return None
    plugins = config.section("plugins")
    backend, escape = resolve_runtime_backend(plugins)
    if escape or backend == RUNTIME_BACKEND_LEGACY_IN_PROCESS or plugins.get("allow_degraded_sandbox"):
        return None
    # Test the actual callable and effective broker grants, not an exporter display name.
    for name in names[1:]:
        adapter = registry.exporters.get(name)
        if adapter is None and name in optional:
            continue  # No consumer can observe a public default file.
        if type(adapter) is not SubprocessExporterAdapter:
            return None
        if not adapter._host.permissions <= {"records:read", "artifacts:write"}:
            return None
    return prepare_deferred_primary(config.workspace, state, run_id, privacy, force=force)


def prepare_deferred_primary(
    workspace: Path, state: StateStore, run_id: str, privacy: DeliveryPrivacy, *, force: bool = False,
) -> DeferredPrimary | None:
    workspace = workspace.resolve()
    output = require_workspace_path(workspace / "output", root=workspace)
    if output != workspace / "output":
        return None
    prior = _prior(state, output, run_id, privacy)
    if prior is None:
        return None
    parent = require_workspace_path(output / "delivery-attempts", root=output)
    if parent != output / "delivery-attempts":
        raise ValueError("独立交付目录的位置已变更")
    parent.mkdir(exist_ok=True)
    key = f"{run_id}:export:default"
    previous = None if force else state.export_commit(key)
    if previous and previous["status"] == "succeeded":
        current = previous["result"]
        files = current.get("files") if isinstance(current, dict) else None
        summary = files.get("summary") if isinstance(files, dict) else None
        existing = Path(summary).parent if isinstance(summary, str) else None
        if (existing is not None and existing.parent == parent and existing.name.startswith("required-")
                and existing.resolve() == existing and existing.is_dir()):
            return DeferredPrimary(workspace, output, existing, run_id, prior[0], prior[1])
    generation = Path(tempfile.mkdtemp(prefix="required-", dir=parent))
    return DeferredPrimary(workspace, output, generation, run_id, prior[0], prior[1])
