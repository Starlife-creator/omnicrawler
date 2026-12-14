"""User policy and shared rendering of records for managed delivery."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.credentials import DELIVERY_ALIAS_SECRET
from ..core.runtime_paths import portable_data_root
from ..core.utils import atomic_write_text
from ..security.redaction import redact_log_text
from .pii_redaction import redact_pii

KINDS = ("email", "phone", "id_card", "bank_card", "ipv4", "secret_token")
DEFAULT_KINDS = KINDS[:4]
ACTIONS = ("label", "mask", "remove", "alias")
_DROP = object()
_Comparable = set[tuple[str, ...]]
_NAMES = {
    "email": {"email", "emailaddress", "mail", "contactemail"},
    "phone": {"phone", "phonenumber", "mobile", "mobilenumber", "telephone", "contactphone"},
    "id_card": {"idcard", "idcardnumber", "identitynumber"},
    "bank_card": {"bankcard", "bankcardnumber", "cardnumber"},
    "secret_token": {"password", "passwd", "secret", "token", "apikey", "authorization",
                     "cookie", "setcookie", "accesstoken", "refreshtoken", "privatekey"},
}


def profile_path() -> Path:
    return portable_data_root() / ".omnicrawler" / "settings" / "delivery-privacy.json"


def read_profile() -> dict[str, Any]:
    try:
        raw = json.loads(profile_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    validate_options(raw, profile=True)
    return dict(raw)


def write_profile(raw: dict[str, Any]) -> None:
    validate_options(raw, profile=True)
    path = profile_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(raw, ensure_ascii=False, indent=2) + "\n")


def validate_options(raw: Any, *, profile: bool = False) -> None:
    keys = {"enabled", "kinds", "action"}
    if not profile:
        keys.add("rules")
    if not isinstance(raw, dict) or set(raw) - keys:
        raise ValueError("交付脱敏配置含未知选项，须为映射")
    if "enabled" in raw and type(raw["enabled"]) is not bool:
        raise ValueError("交付脱敏 enabled 须为布尔值")
    if raw.get("action", "label") not in ACTIONS:
        raise ValueError("交付脱敏 action 须为 label、mask、remove 或 alias")
    kinds = raw.get("kinds", list(DEFAULT_KINDS))
    if not isinstance(kinds, list) or any(value not in KINDS for value in kinds):
        raise ValueError("交付脱敏 kinds 须为支持的类型列表")
    rules = raw.get("rules", [])
    if not isinstance(rules, list):
        raise ValueError("交付脱敏 rules 须为列表")
    seen: set[tuple[str, ...]] = set()
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) != {"path", "action"}:
            raise ValueError("每条交付脱敏规则须声明 path 和 action")
        path = rule["path"]
        if not isinstance(path, list) or not path or any(not isinstance(key, str) or not key for key in path):
            raise ValueError("交付脱敏 path 须为非空字段路径列表")
        if rule["action"] not in (*ACTIONS, "keep") or tuple(path) in seen:
            raise ValueError("交付脱敏规则动作无效或路径重复")
        seen.add(tuple(path))


@dataclass(frozen=True, slots=True)
class DeliveryPrivacy:
    enabled: bool = False
    kinds: frozenset[str] = frozenset(DEFAULT_KINDS)
    action: str = "label"
    rules: Mapping[tuple[str, ...], str] = field(default_factory=dict)
    hints: Mapping[str, str] = field(default_factory=dict)
    scope: str = ""
    alias_key: bytes = field(default=b"", repr=False)

    def fingerprint(self) -> str:
        rules = [[list(path), action] for path, action in sorted(self.rules.items())]
        # Revision 2 also protects rejected field-alias observations. An old
        # successful export may still contain them: invalidate that checkpoint.
        body = json.dumps([2, self.enabled, sorted(self.kinds), self.action, rules, sorted(self.hints.items())],
                          ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if self.alias_key:
            return hmac.new(self.alias_key, self.scope.encode("utf-8") + b"\0" + body, hashlib.sha256).hexdigest()
        return hashlib.sha256(body).hexdigest()

    def _replacement(self, action: str, kind: str, value: str) -> str:
        if action == "remove":
            return ""
        if action == "mask":
            return value[:2] + "*" * (len(value) - 4) + value[-2:] if len(value) > 4 else "*" * len(value)
        if action == "alias":
            subject = json.dumps([self.scope, kind, value], ensure_ascii=False).encode("utf-8")
            return "alias:" + hmac.new(self.alias_key, subject, hashlib.sha256).hexdigest()[:24]
        return f"[REDACTED:{kind}]"

    def sanitize(
        self, value: Any, *, counts: Counter[str] | None = None, comparable: _Comparable | None = None,
    ) -> Any:
        if not self.enabled:
            return value
        return self._transform(value, (), counts if counts is not None else Counter(), {}, comparable=comparable)

    def record(self, data: Any, evidence: Any, counts: Counter[str]) -> tuple[Any, Any]:
        if not self.enabled:
            return data, evidence
        originals: dict[str, str] = {}
        # Alias conflicts may carry a rejected observation only in evidence, not
        # in the final data. Project the *canonical field's* privacy rule onto
        # its observed alternatives before sanitizing unstructured evidence.
        data = self._protect_conflict_values(data, evidence, counts, originals)
        clean_data = self._transform(data, (), counts, originals)
        clean_evidence = self._transform(evidence, (), counts, originals, is_evidence=True)
        return clean_data, clean_evidence

    def prepare_aliases_for_projection(
        self, data: Any, evidence: Any, *, comparable: _Comparable | None = None,
    ) -> Any:
        """Constrain retained aliases *before* selecting fields for external delivery."""
        if not self.enabled or not evidence:
            return data
        # Only the selected record fields reach the delivery and its counters;
        # provenance is an internal constraint, never an extra exported field.
        return self._protect_conflict_values(data, evidence, Counter(), {}, comparable=comparable)

    def _protect_conflict_values(
        self, data: Any, evidence: Any, counts: Counter[str], originals: dict[str, str],
        *, comparable: _Comparable | None = None,
    ) -> Any:
        if not isinstance(data, dict) or not isinstance(evidence, dict):
            return data
        projected = data.copy()
        for key, entries in evidence.items():
            if (not isinstance(key, str) or not re.fullmatch(r"_field_alias_conflicts(?:_[0-9]+)?", key)
                    or not isinstance(entries, list)):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                target, values = entry.get("field"), entry.get("values")
                if not isinstance(target, str) or not isinstance(values, dict) or len(values) < 2:
                    continue
                kind = self._kind((target,))
                if (self.rules.get((target,)) in (None, "keep") and kind not in self.kinds | {"secret_token"}):
                    continue
                if self.rules.get((target,)) == "keep" and kind != "secret_token":
                    continue
                for source, value in values.items():
                    # Never add an evidence-only value back to data. Even when
                    # drop_source=True, remember it so copied evidence is clean.
                    retained = source != target and source in projected and projected[source] == value
                    # The canonical rule applies here, but only a retained source
                    # path can lose comparison evidence in the projected row.
                    safe = self._transform(value, (target,), counts, originals,
                                           comparable=comparable if retained else None, alias_root=source)
                    if retained:
                        if safe is _DROP:
                            projected.pop(source)
                        else:
                            projected[source] = safe
        return projected

    def _kind(self, path: tuple[str, ...]) -> str:
        if not path:
            return ""
        if path[0] in self.hints and len(path) == 1:
            return self.hints[path[0]]
        leaf = re.sub(r"[-_\s]+", "", path[-1].casefold())
        return next((kind for kind, names in _NAMES.items() if leaf in names), "")

    def _remember_removed(
        self, value: Any, originals: dict[str, str], *, comparable: _Comparable | None = None,
        path: tuple[str, ...] = (),
    ) -> None:
        # Mark only paths actually present in the removed subtree. A selected
        # sibling can be absent, and delivery views never index into arrays.
        if comparable is not None:
            comparable.discard(path)
        if isinstance(value, dict) and comparable:
            for name, child in value.items():
                self._remember_removed(child, originals, comparable=comparable, path=(*path, str(name)))
        elif isinstance(value, (dict, list)):
            for child in value.values() if isinstance(value, dict) else value:
                self._remember_removed(child, originals)
        elif isinstance(value, (str, int, float)) and not isinstance(value, bool) and value != "":
            originals[str(value)] = ""

    def _transform(
        self, value: Any, path: tuple[str, ...], counts: Counter[str], originals: dict[str, str],
        *, is_evidence: bool = False, inherited: tuple[str, str] | None = None,
        comparable: _Comparable | None = None, alias_root: str | None = None,
    ) -> Any:
        if len(path) > 64:
            raise ValueError("交付脱敏的数据嵌套超过限制")
        named = self._kind(path)
        rule = self.rules.get(path)
        if named == "secret_token":
            rule = "label"
        current = (rule, named or "field") if rule and (rule != "keep" or not is_evidence) else inherited
        if current is None and named in (self.kinds | {"secret_token"}):
            current = (self.action, named) if named != "secret_token" else ("label", named)
        selected_path = (alias_root, *path[1:]) if comparable is not None and alias_root is not None else path
        if current and current[0] == "remove" and path:
            counts[current[1]] += 1
            if not is_evidence:
                self._remember_removed(value, originals, comparable=comparable, path=selected_path)
            return _DROP
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for name, item in value.items():
                if self.sensitive_key(str(name)):
                    counts["field_name"] += 1
                    continue
                item_value = self._transform(item, (*path, str(name)), counts, originals,
                                             is_evidence=is_evidence, inherited=current,
                                             comparable=comparable, alias_root=alias_root)
                if item_value is not _DROP:
                    result[name] = item_value
            return result
        if isinstance(value, list):
            return [
                None if (item := self._transform(child, (*path, str(index)), counts, originals,
                                                is_evidence=is_evidence, inherited=current, comparable=comparable,
                                                alias_root=alias_root)) is _DROP else item
                for index, child in enumerate(value)
            ]
        if value is None or isinstance(value, bool) or value == "":
            return value
        if is_evidence and isinstance(value, (str, int, float)) and str(value) in originals:
            return originals[str(value)]
        if current and current[0] == "keep":
            kept = redact_log_text(value) if isinstance(value, str) else value
            if comparable is not None and kept != value:
                comparable.discard(selected_path)
            return kept
        if current:
            if comparable is not None:
                # Masking may return the very same characters (literal stars).
                comparable.discard(selected_path)
            action, kind = current
            clean = self._replacement(action, kind, str(value))
            counts[kind] += 1
            if isinstance(value, (str, int, float)) and not is_evidence:
                originals[str(value)] = clean
            return clean
        if not isinstance(value, str):
            return value
        text = redact_log_text(value)
        if text != value:
            counts["credential"] += 1
        if is_evidence and originals:
            # A field marked sensitive can also appear in unstructured evidence.
            for raw in sorted(originals, key=len, reverse=True):
                if raw in text:
                    text = text.replace(raw, originals[raw])
                    counts["field"] += 1
        redacted = redact_pii(text, kinds=self.kinds,
                              replacement=lambda kind, raw: self._replacement(self.action, kind, raw))
        counts.update(redacted.counts)
        if comparable is not None and (text != value or redacted.counts):
            comparable.discard(selected_path)
        return redacted.text

    def sensitive_key(self, name: str) -> bool:
        return self.enabled and (redact_log_text(name) != name or
                                 bool(redact_pii(name, kinds=self.kinds).counts))


_ACTIVE_PRIVACY: ContextVar[DeliveryPrivacy | None] = ContextVar("delivery_privacy", default=None)


@contextmanager
def delivery_privacy_session(policy: DeliveryPrivacy) -> Iterator[None]:
    reset = _ACTIVE_PRIVACY.set(policy)
    try:
        yield
    finally:
        _ACTIVE_PRIVACY.reset(reset)


def delivery_privacy(config: Any, *, sharing: bool = False) -> DeliveryPrivacy:
    active = _ACTIVE_PRIVACY.get()
    if active is not None and not sharing:
        return active
    if config is None:
        return DeliveryPrivacy()
    project = config.section("outputs").get("privacy")
    if project is None and not sharing:
        return DeliveryPrivacy()
    if project is not None:
        validate_options(project)
    raw = {**read_profile(), **(project or {})}
    enabled = raw.get("enabled", True)
    if not enabled:
        return DeliveryPrivacy()
    rules = {tuple(rule["path"]): rule["action"] for rule in raw.get("rules", [])}
    fields = config.section("extract").get("fields", {})
    hints = {name: rule["sensitive_type"] for name, rule in fields.items()
             if isinstance(rule, dict) and rule.get("sensitive_type") in KINDS} if isinstance(fields, dict) else {}
    action = raw.get("action", "label")
    key = b""
    if action == "alias" or "alias" in rules.values():
        from ..core.credentials import get_secret

        key = get_secret(DELIVERY_ALIAS_SECRET).encode("utf-8")
        if not key:
            raise ValueError("交付代号需要配置宿主凭据")
    scope = str(config.section("project").get("task_id") or config.workspace)
    return DeliveryPrivacy(True, frozenset(raw.get("kinds", DEFAULT_KINDS)), action, rules, hints, scope, key)
