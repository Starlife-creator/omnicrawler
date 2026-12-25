"""Versioned offline corpus catalog and site-capsule materializer."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

WEB_STRUCTURES = (
    "static_article", "static_list", "nested_sections", "spa_react", "spa_vue", "infinite_scroll", "modal_content",
    "shadow_dom", "iframe", "login_form", "session_cookie", "search_form", "faceted_search", "table", "cards",
    "wordpress", "drupal", "mediawiki", "discourse", "multilingual", "redirect_chain", "encoding_legacy",
)
INTERACTIONS = ("page_number", "next_button", "cursor", "load_more", "infinite", "date_range", "search", "login", "modal", "tab", "same_url")
API_PATTERNS = ("rest_offset", "rest_cursor", "rest_nested", "graphql_query", "graphql_cursor", "form_post", "json_lines", "sse", "websocket", "long_poll", "unstable_schema")
PDF_LAYOUTS = (
    "text", "scan", "table", "double_column", "rotated", "damaged", "mixed_text_scan", "forms", "footnotes", "headers",
    "toc", "embedded_fonts", "cjk", "rtl", "figures", "multi_page_table", "stamp", "handwriting", "low_contrast", "encrypted",
)
SECURITY_ATTACKS = ("zip_bomb", "zip_slip", "csv_formula", "ssrf", "dns_rebinding", "redirect_escape", "prompt_injection", "oversized_response", "credential_exfiltration", "plugin_escape")
_CAPSULE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")


@dataclass(frozen=True, slots=True)
class SiteCapsule:
    capsule_id: str
    category: str
    snapshot: str
    dom: str
    resources: tuple[str, ...]
    har: dict[str, object]
    actions: tuple[dict[str, str], ...]
    cookie_names: tuple[str, ...]
    expected: dict[str, object]
    quality: dict[str, float]
    simulated_delay_ms: int = 0
    simulated_failure: str = ""


def minimum_catalog() -> dict[str, tuple[str, ...]]:
    return {"web": WEB_STRUCTURES, "interactions": INTERACTIONS, "api": API_PATTERNS, "pdf": PDF_LAYOUTS, "security": SECURITY_ATTACKS}


def materialize_capsule(root: Path, capsule: SiteCapsule) -> Path:
    if not _CAPSULE_ID.fullmatch(capsule.capsule_id):
        raise ValueError("capsule_id 必须是小写字母/数字开头、最多64字符的安全单段目录名")
    root_resolved = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    target = (root_resolved / capsule.capsule_id).resolve()
    if target.parent != root_resolved or not target.is_relative_to(root_resolved):
        raise ValueError("capsule_id 落点越过语料根目录")
    target.mkdir(parents=True, exist_ok=True)
    for name, content in (("page.html", capsule.snapshot), ("dom.html", capsule.dom),
                          ("capsule.json", json.dumps(asdict(capsule), ensure_ascii=False, indent=2))):
        destination = target / name
        if destination.is_symlink() or (destination.exists() and not destination.resolve().is_relative_to(target)):
            raise ValueError(f"拒绝写入符号链接或越界目标: {name}")
        destination.write_text(content, encoding="utf-8")
    return target


def validate_capsule(path: Path) -> tuple[str, ...]:
    errors = []
    if not path.is_dir():
        return ("胶囊路径不存在或不是目录",)
    for name in ("page.html", "dom.html", "capsule.json"):
        candidate = path / name
        if candidate.is_symlink():
            errors.append(f"{name} 不得是符号链接")
        elif not candidate.is_file():
            errors.append(f"缺少 {name}")
    try:
        value = json.loads((path / "capsule.json").read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("capsule.json 顶层必须是对象")
        capsule_id = value.get("capsule_id")
        if not isinstance(capsule_id, str) or capsule_id != path.name or not _CAPSULE_ID.fullmatch(capsule_id):
            errors.append("capsule_id 与目录名不符或不安全")
        category = value.get("category")
        if not isinstance(category, str) or category not in minimum_catalog():
            errors.append("category 不在基准五维目录内")
        cookie_names = value.get("cookie_names", [])
        if not isinstance(cookie_names, list) or not all(isinstance(item, str) for item in cookie_names):
            errors.append("cookie_names 必须是字符串数组")
            cookie_names = []
        if any("password" in item.casefold() or "token" in item.casefold() for item in cookie_names):
            errors.append("Cookie清单疑似包含凭据而非名称")
        if not isinstance(value.get("expected"), dict) or not isinstance(value.get("quality"), dict):
            errors.append("expected/quality 必须是对象")
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        errors.append("capsule.json 无法解析")
    return tuple(errors)
