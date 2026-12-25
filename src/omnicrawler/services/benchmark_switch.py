"""Per-task-family shadow comparison and single-writer benchmark switching (K74/G99).

The board records proofs; it does not execute arms or mutate active task data.
A switch requires an already-recorded read-only shadow comparison, an approved
candidate, and the current writer identity. Rollback must be requested by an
independent operator, and retirement only for inactive arms with zero consumers.
"""
from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

_ROLES = frozenset({"old", "interaction", "fullstack"})


def workspace_digest(root: str | Path) -> str:
    """Hash relative paths and bytes; used as before/after shadow read-only proof."""
    base = Path(root).resolve()
    digest = hashlib.sha256()
    if base.is_file():
        digest.update(b"file\0")
        digest.update(base.read_bytes())
        return digest.hexdigest()
    if not base.is_dir():
        raise FileNotFoundError(str(base))
    for path in sorted(base.rglob("*")):
        if path.is_symlink():
            raise ValueError("workspace digest refuses symlink entries")
        if path.is_file():
            rel = path.relative_to(base).as_posix().encode("utf-8")
            digest.update(b"f\0" + rel + b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        elif path.is_dir():
            digest.update(b"d\0" + path.relative_to(base).as_posix().encode("utf-8") + b"\0")
    return digest.hexdigest()


class BenchmarkSwitchBoard:
    """Pure state board for approved shadow runs, switches, rollback and retirement."""

    def __init__(self, state: Mapping[str, Any] | None = None) -> None:
        self._state: dict[str, Any] = copy.deepcopy(dict(state)) if state is not None else {"families": {}}
        if not isinstance(self._state.get("families"), dict):
            self._state["families"] = {}

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self._state)

    def save(self, path: str | Path) -> Path:
        """Atomically persist the board snapshot as UTF-8 JSON."""
        target = Path(path)
        if target.is_symlink():
            raise ValueError("switch board state refuses symlink target")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_text(json.dumps(self.snapshot(), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                              encoding="utf-8")
        temporary.replace(target)
        return target

    @classmethod
    def load(cls, path: str | Path) -> BenchmarkSwitchBoard:
        """Load a persisted snapshot; malformed state is rejected rather than reset."""
        try:
            state = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("switch board state could not be read") from exc
        if not isinstance(state, dict) or not isinstance(state.get("families"), dict):
            raise ValueError("switch board state must contain a families mapping")
        return cls(state)

    @staticmethod
    def make_shadow_proof(active_root: str | Path, shadow_root: str | Path,
                          runner: Callable[[Path], Any], *, correctness_ok: bool,
                          quality: float, cost: float) -> dict[str, Any]:
        """Run a candidate in an isolated directory and prove the active workspace stayed byte-identical."""
        active = Path(active_root).resolve()
        shadow = Path(shadow_root).resolve()
        if not active.is_dir():
            raise ValueError("active workspace must exist")
        if shadow == active or shadow.is_relative_to(active):
            raise ValueError("shadow workspace must be outside the active workspace")
        before = workspace_digest(active)
        runner(shadow)
        after = workspace_digest(active)
        return {"workspace_before": before, "workspace_after": after,
                "writes": 0 if before == after else 1, "correctness_ok": correctness_ok,
                "quality": quality, "cost": cost}

    def register_family(self, family: str, arms: Sequence[Mapping[str, Any]], *,
                        active_arm: str, approved_by: str) -> None:
        if not isinstance(family, str) or not family.strip() or family in self._state["families"]:
            raise ValueError("family must be new non-empty id")
        if not isinstance(approved_by, str) or not approved_by.strip():
            raise ValueError("approved_by is required")
        if len(arms) < 2:
            raise ValueError("at least two approved arms are required")
        by_id: dict[str, dict[str, Any]] = {}
        roles: set[str] = set()
        for arm in arms:
            arm_id = arm.get("arm_id")
            role = arm.get("role")
            digest = arm.get("package_digest")
            if (not isinstance(arm_id, str) or not arm_id or arm_id in by_id
                    or role not in _ROLES
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(ch not in "0123456789abcdef" for ch in digest)
                    or not isinstance(arm.get("approved_by"), str) or not arm["approved_by"].strip()):
                raise ValueError("invalid or duplicate arm")
            by_id[arm_id] = {"arm_id": arm_id, "role": role, "package_digest": digest,
                             "approved_by": arm["approved_by"], "shadows": {},
                             "retirement_requested": False}
            roles.add(role)
        if roles != _ROLES:
            raise ValueError("family must include old, interaction and fullstack arms")
        if active_arm not in by_id or by_id[active_arm]["role"] != "old":
            raise ValueError("active arm must be the initial old arm")
        self._state["families"][family] = {
            "arms": by_id, "active": active_arm, "epoch": 0, "writer": None,
            "history": [], "consumers": {arm_id: 0 for arm_id in by_id},
        }

    def record_shadow(self, family: str, arm_id: str, proof: Mapping[str, Any]) -> None:
        family_state = self._family(family)
        arm = self._arm(family_state, arm_id)
        before, after = proof.get("workspace_before"), proof.get("workspace_after")
        writes, correctness = proof.get("writes"), proof.get("correctness_ok")
        quality, cost = proof.get("quality"), proof.get("cost")
        if (not isinstance(before, str) or not before or before != after
                or writes != 0 or correctness is not True):
            raise ValueError("shadow proof must be read-only and correct")
        if (isinstance(quality, bool) or not isinstance(quality, (int, float)) or not 0 <= quality <= 1
                or isinstance(cost, bool) or not isinstance(cost, (int, float)) or cost < 0):
            raise ValueError("quality/cost out of range")
        arm["shadows"][str(arm_id)] = {
            "workspace_before": before, "workspace_after": after, "writes": 0,
            "correctness_ok": True, "quality": float(quality), "cost": float(cost),
        }

    def switch(self, family: str, winner: str, *, approved_by: str, writer_id: str) -> dict[str, Any]:
        family_state = self._family(family)
        arm = self._arm(family_state, winner)
        if (not isinstance(approved_by, str) or not approved_by.strip()
                or approved_by.strip().casefold() != str(arm["approved_by"]).strip().casefold()):
            raise ValueError("winner must be approved")
        if not isinstance(writer_id, str) or not writer_id.strip():
            raise ValueError("writer_id is required")
        current_writer = family_state.get("writer")
        if current_writer is not None and current_writer != writer_id:
            raise ValueError("another single writer owns this family")
        if winner == family_state["active"]:
            raise ValueError("winner is already active")
        proof = arm["shadows"].get(winner)
        if proof is None:
            raise ValueError("winner has no approved read-only shadow proof")
        previous = family_state["active"]
        family_state["epoch"] += 1
        family_state["active"] = winner
        family_state["writer"] = writer_id
        record = {"epoch": family_state["epoch"], "from": previous, "to": winner,
                  "by": approved_by, "writer": writer_id}
        family_state["history"].append(record)
        return record

    def rollback(self, family: str, *, actor: str, writer_id: str) -> dict[str, Any]:
        family_state = self._family(family)
        if not family_state["history"]:
            raise ValueError("no previous version to roll back to")
        previous = family_state["history"][-1]
        if not isinstance(actor, str) or not actor.strip() or actor == previous["by"]:
            raise ValueError("rollback requires an independent actor")
        if not isinstance(writer_id, str) or not writer_id.strip():
            raise ValueError("writer_id is required")
        target = previous["from"]
        family_state["epoch"] += 1
        family_state["active"] = target
        family_state["writer"] = writer_id
        record = {"epoch": family_state["epoch"], "from": previous["to"], "to": target,
                  "by": actor, "writer": writer_id, "rollback": True}
        family_state["history"].append(record)
        return record

    def request_retirement(self, family: str, arm_id: str, *, consumers: int) -> None:
        family_state = self._family(family)
        arm = self._arm(family_state, arm_id)
        if arm_id == family_state["active"]:
            raise ValueError("cannot retire the active arm")
        if type(consumers) is not int or consumers != 0:
            raise ValueError("retirement requires zero consumers")
        arm["retirement_requested"] = True

    def _family(self, family: str) -> dict[str, Any]:
        try:
            return self._state["families"][family]
        except KeyError:
            raise ValueError("unknown task family") from None

    @staticmethod
    def _arm(family_state: Mapping[str, Any], arm_id: str) -> dict[str, Any]:
        arm = family_state["arms"].get(arm_id)
        if arm is None:
            raise ValueError("unknown arm")
        return arm
