"""初始化命令：从模板生成新项目配置。"""

from __future__ import annotations

import copy
import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import yaml

from ..templates.template_catalog import bundled_template_catalog, user_template_dirs

# B09-002：name 参与文件路径构造，必须为纯文件名（拒绝路径分隔符与穿越段）。
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

# B3：legacy 平面模板退役后的名字别名 —— 旧名继续可用，落到等价的新结构模板
# （2026-09-23 删除根目录 20 个 legacy 模板；保留 CLI 兼容面，旧脚本/文档里
# 的 --template static_html 不至于 FileNotFoundError）。别名值按**文件相对路径**
# 书写（init 按 _find_template 的文件名解析，不是元数据 id）。
# 无等价新模板的旧名（url_list / httpx_async / incremental / focused）不别名，
# 继续走 examples/configs 的第二级查找。
_TEMPLATE_ALIASES: dict[str, str] = {
    "static_html": "generic/single_page",
    "rest_api": "protocols/rest_offset",
    "graphql": "protocols/graphql",
    "feed": "protocols/feed",
    "sitemap": "protocols/sitemap",
    "sse": "protocols/sse",
    "websocket": "protocols/websocket",
    "long_poll": "protocols/long_poll",
    "browser": "generic/spa_api_discovery",
    "media": "generic/media_gallery",
    "table": "generic/html_table",
    "crawl_bfs": "generic/list_detail",
    "crawl_dfs": "generic/list_detail",
    "authenticated": "authenticated/form_login",
    "form": "generic/search_form",
    "pdf_end_to_end": "documents/pdf_collection",
}


def localized_project_id(name: str) -> str:
    """Keep the display name in the config, never use it as a portable path."""
    if not name.strip() or len(name) > 64 or not name.isprintable() or any(
        part in name for part in ("..", "/", chr(92))
    ):
        raise ValueError(f"Invalid project name: {name!r}")
    return "project-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:24]


def _create_once(target: Path, payload: bytes) -> None:
    """Make complete bytes visible only if the destination does not exist."""
    handle = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(payload)
        if os.name == "nt":
            temporary.rename(target)  # Windows rename fails if the destination exists
        else:
            os.link(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def execute(template: str, output: str, name: str) -> dict[str, Any]:
    bundled = Path(__file__).resolve().parent.parent / "templates"
    data = _draft_config(template, bundled)
    target_dir = Path(output).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    # B09-002：name 必须为纯文件名（拒绝 / \ .. 与路径穿越）；写盘前断言落点仍在 target_dir 内。
    project_id = name if name.isascii() else localized_project_id(name)
    if name.isascii() and not _NAME_RE.fullmatch(name):
        raise ValueError(
            f"项目名非法（仅允许字母数字 _ . -，且不以 . 或 - 开头，最长 64 字符）: {name!r}"
        )
    target = (target_dir / f"{project_id}.yaml").resolve()
    if target.parent != target_dir:
        raise ValueError(f"目标路径越出输出目录: {target}")
    if target.exists():
        raise FileExistsError(f"目标已存在，不会覆盖: {target}")
    data.setdefault("project", {})["name"] = name
    data["project"]["workspace"] = f"work/{project_id}"
    data.setdefault("outputs", {})["privacy"] = {}
    if project_id != name:
        data["project"]["task_id"] = project_id
    _create_once(target, yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode("utf-8"))
    # pdf_end_to_end 特判按**用户原始请求名**判定（别名改向后仍要带上 bundled/pdf 资产，
    # documents/pdf_collection 的 processors 引用 builtin:pdf/generic_template.yaml）。
    if template == "pdf_end_to_end":
        bundled_pdf = bundled / "pdf"
        target_pdf = target_dir / "pdf"
        target_pdf.mkdir(parents=True, exist_ok=True)
        for item in bundled_pdf.iterdir():
            destination = target_pdf / item.name
            if item.is_file():
                try:
                    _create_once(destination, item.read_bytes())
                except FileExistsError:
                    pass  # Already provided by the user or a concurrent initializer.
    return {"created": str(target), "next": f"omnicrawler validate -c {target}"}


def _draft_config(requested: str, bundled: Path) -> dict[str, Any]:
    # Preserve the built-in default and legacy aliases even if a local catalog
    # publishes one of these historical spellings. Explicit stable IDs follow
    # the same offline catalog and override order as `templates list`.
    if requested not in _TEMPLATE_ALIASES and requested != "generic/single_page":
        catalog = bundled_template_catalog(user_template_dirs(Path.cwd()))
        # Use only an advertised ID, not a fuzzy file stem/display name. Copy
        # the parsed document so the selected version is also the one written.
        for record in catalog.discover():
            if record.metadata.template_id == requested:
                return copy.deepcopy(dict(record.config))

    # Keep older package-relative filenames and source-tree examples working;
    # local/installed templates are never guessed by basename.
    legacy = _TEMPLATE_ALIASES.get(requested, requested)
    examples = Path(__file__).resolve().parents[3] / "examples" / "configs"
    source = _find_template(bundled, legacy) or _find_template(examples, legacy)
    if source:
        document = yaml.safe_load(source.read_text(encoding="utf-8"))
        if isinstance(document, dict) and "project" in document and "source" in document:
            return document
    raise FileNotFoundError(f"模板不存在: {requested}；请在当前工作目录运行 omnicrawler templates list 查看可用 ID")


def _find_template(base_dir: Path, template: str) -> Path | None:
    """Resolve legacy relative file names only inside their original root."""
    relative = Path(template)
    if not relative.parts or relative.anchor or ".." in relative.parts:
        return None
    base_dir = base_dir.resolve()
    for ext in (".yaml", ".yml"):
        candidate = (base_dir / f"{template}{ext}").resolve()
        if candidate.is_relative_to(base_dir) and candidate.is_file():
            return candidate
    return None
