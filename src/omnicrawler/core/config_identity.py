"""Location-independent configuration identity for relocated archive previews."""
from __future__ import annotations

import hashlib
import json
from typing import Any


def config_identity_digest(config: Any) -> str:
    """Hash the semantic configuration while ignoring workspace/root location fields."""
    raw = dict(config.raw)
    project = raw.get("project")
    if isinstance(project, dict):
        raw["project"] = {key: value for key, value in project.items() if key not in {"workspace", "root"}}
    return hashlib.sha256(json.dumps(raw, sort_keys=True, default=str).encode()).hexdigest()
