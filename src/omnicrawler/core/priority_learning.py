"""Run-local, pre-visit URL-yield learning for the existing priority frontier."""
from __future__ import annotations

import hashlib
import json
import math
import re
import urllib.parse
from typing import Any

_ALPHA = re.compile(r"[^\W\d_]+", re.UNICODE)
_MAX_FEATURES = 48
_MAX_WEIGHT = 2.0
_MAX_PREDICTION = 4.0


def _tokens(text: str) -> list[str]:
    """Lowercase alphabetic tokens; digit-only ids are deliberately absent."""
    return [item for item in _ALPHA.findall(text.casefold()) if item]


def visible_features(url: str, anchor: str, depth: int) -> tuple[str, ...]:
    """Candidate-only features: URL shape and anchor text, never fetched content."""
    split = urllib.parse.urlsplit(url)
    path = urllib.parse.unquote(split.path)
    features: list[str] = []
    for index, segment in enumerate(item for item in path.split("/") if item):
        words = _tokens(segment)
        for word in words:
            features.append(f"seg:{word}")
            if index < 3:
                features.append(f"pos{index}:{word}")
        if not words:
            features.append(f"digit:{index}")
    for name in sorted({name.casefold() for name, _ in urllib.parse.parse_qsl(split.query, keep_blank_values=True)}):
        if name and _tokens(name):
            features.append("param:" + "_".join(_tokens(name)))
    features.extend("anchor:" + word for word in _tokens(anchor))
    features.append(f"depth:{min(max(int(depth), 0), 8)}")
    # Stable feature order makes ties reproducible and updates independent of hash seed.
    unique = sorted(set(features))
    return tuple(unique[:_MAX_FEATURES])


class PriorityLearning:
    """Small passive-aggressive linear ranker over pre-visit URL/anchor features.

    Reward is the number of newly accepted business unique entities on a page
    (falling back to inserted rows when no usable deduplicate_by key is declared).
    Only earlier observed outcomes set weights for later candidate decisions. A
    candidate's own fetched content is never a feature. Scores are clipped so a
    learned preference cannot exceed the static priority scale or bypass the
    existing pagination turn / robots / scope / depth rules.
    """

    def __init__(self) -> None:
        self._weights: dict[str, float] = {}
        self._seen_entities: set[bytes] = set()
        self._entity_limit = 131072
        self.bias = 0.5
        self.observations = 0
        self.decisions = 0       # learning candidates actually claimed
        self.scored_links = 0    # candidates scored at discovery
        self.rescores = 0
        self.rewrites = 0
        self.rescore_rows = 0
        self.rescore_at_cap = 0
        self.observe_seconds = 0.0
        self.rescore_seconds = 0.0
        self.entity_tracking_truncated = False
        self.absolute_error = 0.0
        self.last_prediction: float | None = None
        self.last_reward: int | None = None
        self._last_error: float | None = None

    def count_new_entities(
        self, records: list[Any], keys: tuple[str, ...], fallback: int = 0,
    ) -> int:
        """Count distinct non-empty business-key tuples not seen earlier in this run.

        Storage rows remain content-addressed for provenance; a same-key price
        revision is an update, not a new business entity. Without configured keys
        fall back to inserted rows. Once the bounded set fills, award nothing new
        rather than guessing from inserted rows.
        """
        if not keys:
            valid_rows = 0
            for record in records:
                evidence = getattr(record, "evidence", None)
                quality = evidence.get("_quality") if isinstance(evidence, dict) else None
                if isinstance(quality, dict) and quality.get("review_required") is True:
                    continue
                valid_rows += 1
            return min(fallback, valid_rows)
        counted = 0
        had_usable_key = False
        for record in records:
            data = getattr(record, "data", None)
            if not isinstance(data, dict):
                continue
            values = [data.get(key) for key in keys]
            if any(value in (None, "", []) for value in values):
                continue
            had_usable_key = True
            evidence = getattr(record, "evidence", None)
            quality = evidence.get("_quality") if isinstance(evidence, dict) else None
            if isinstance(quality, dict) and quality.get("review_required") is True:
                continue
            try:
                payload = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            except (TypeError, ValueError):
                return fallback
            digest = hashlib.sha256(payload.encode("utf-8")).digest()
            if digest in self._seen_entities:
                continue
            if len(self._seen_entities) >= self._entity_limit:
                self.entity_tracking_truncated = True
                return 0
            self._seen_entities.add(digest)
            counted += 1
        # A declared deduplicate_by key is a business contract: a page whose
        # records all miss the key must not earn the inserted-row fallback. That
        # fallback applies only when no deduplicate_by key was configured at all.
        return counted if had_usable_key else 0

    def features(self, url: str, anchor: str, depth: int) -> tuple[str, ...]:
        return visible_features(url, anchor, depth)

    def predict(self, features: tuple[str, ...]) -> float:
        if not features:
            return round(max(-_MAX_PREDICTION, min(_MAX_PREDICTION, self.bias)), 6)
        mean = sum(self._weights.get(name, 0.0) for name in features) / math.sqrt(len(features))
        return round(max(-_MAX_PREDICTION, min(_MAX_PREDICTION, self.bias + mean)), 6)

    def observe(self, features: tuple[str, ...], reward: int, *, predicted: float | None = None) -> float | None:
        """Update after a page outcome and return its pre-update prediction error."""
        if isinstance(reward, bool) or not isinstance(reward, int) or reward < 0:
            raise ValueError("reward must be a non-negative integer")
        prediction = self.predict(features) if predicted is None else predicted
        error = float(reward) - float(prediction)
        denominator = 2.0 if features else 1.0
        scale = math.sqrt(len(features)) if features else 1.0
        step = error / denominator
        self.bias = max(-_MAX_WEIGHT, min(_MAX_WEIGHT, self.bias + step))
        if features:
            for name in features:
                changed = self._weights.get(name, 0.0) + step / scale
                self._weights[name] = max(-_MAX_WEIGHT, min(_MAX_WEIGHT, changed))
        self.observations += 1
        self.absolute_error += abs(error)
        self.last_prediction = prediction
        self.last_reward = reward
        self._last_error = error
        return error

    def receipt(self) -> dict[str, Any]:
        return {
            "policy": "visible_url_anchor_pa_v1",
            "observations": self.observations,
            "decisions": self.decisions,
            "scored_links": self.scored_links,
            "rescores": self.rescores,
            "rewrites": self.rewrites,
            "rescore_rows": self.rescore_rows,
            "rescore_at_cap": self.rescore_at_cap,
            "observe_ms": round(self.observe_seconds * 1000, 4),
            "rescore_ms": round(self.rescore_seconds * 1000, 4),
            "seen_entities": len(self._seen_entities),
            "entity_tracking_truncated": self.entity_tracking_truncated,
            "feature_count": len(self._weights),
            "mean_absolute_error": round(self.absolute_error / self.observations, 6) if self.observations else None,
            "last_prediction": self.last_prediction,
            "last_reward": self.last_reward,
            "last_error": round(self._last_error, 6) if self._last_error is not None else None,
            "score_bounds": [-_MAX_PREDICTION, _MAX_PREDICTION],
            "uses_visited_content_as_feature": False,
        }
