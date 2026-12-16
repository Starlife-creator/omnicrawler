"""Private evidence carried from one verified template selection into the host run."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .capture import config_digest

if TYPE_CHECKING:
    from ..core.config import AppConfig


@dataclass(frozen=True, slots=True)
class VerifiedLocalTemplateLaunch:
    template_id: str
    version: str
    catalog_content_sha256: str
    entry_sha256: str
    package_manifest_sha256: str
    template_sha256: str
    config_sha256: str
    config_file: Path
    rendered_yaml: bytes
    project_root: Path
    workspace: Path

    def start_details(self, config: AppConfig) -> dict[str, Any]:
        """Refuse changed effective config; the stored draft is never loaded for this run."""
        if (
            (config.path, config.root, config.workspace) != (self.config_file, self.project_root, self.workspace)
            or config_digest(config) != self.config_sha256
        ):
            raise ValueError("已验模板任务配置已改变，未开始运行")
        try:
            with self.config_file.open("rb") as stream:
                disk_yaml = stream.read(len(self.rendered_yaml) + 1)
        except OSError:
            raise ValueError("已验模板任务文件不可读，未开始运行") from None
        if disk_yaml != self.rendered_yaml:
            raise ValueError("已验模板任务文件已改变，未开始运行")
        return {
            "format": 1,
            "kind": "template",
            "id": self.template_id,
            "version": self.version,
            "catalog_content_sha256": self.catalog_content_sha256,
            "entry_sha256": self.entry_sha256,
            "package_manifest_sha256": self.package_manifest_sha256,
            "template_sha256": self.template_sha256,
            "config_sha256": self.config_sha256,
            "rendered_yaml_sha256": hashlib.sha256(self.rendered_yaml).hexdigest(),
        }
