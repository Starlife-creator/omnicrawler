"""`tests/unit/` 共用判据与隔离。

## 一、文档工作台可安装性判据

2026-11-18 的 `817bccc5` 把 PDF / convertx / document_ir **整体迁出**为
可选插件 `document-workbench`。于是主仓里依赖这些能力的测试出现两种情况：

* **能力缺失导致的失败** —— `omnicrawler pdf --help` 只输出「插件未安装」提示，
  退出码 1，而测试断言的是插件的帮助文本；
* **能力缺失被误当成缺陷** —— 只看红绿会以为代码坏了，实际是可选依赖未装。

这类测试正确做法是 **skip**，不是改断言迁就缺失，也不是删掉测试。
判据用 `document_capability()` —— 那是 CLI 自己判断能力的同一个入口，
不会出现「测试以为装了、CLI 以为没装」的分歧。

市场安装**只有 GUI 入口、没有 CLI**，测试环境无法在一条命令里准备好它。
将来若有 CLI 安装路径，这个 skip 会自动消失（判据随之变真）。

## 二、工作区隔离

对指向仓库 work/ 的 AppConfig 使用当前用例的独立临时目录。
不创建、不清理、不替换仓库真实的 work/ 或其占位文件。
"""
from __future__ import annotations

from functools import wraps
from pathlib import Path

import pytest

#: 项目根（`tests/unit/` 往上两级）。
_PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: 测试共用的工作目录。
_WORK = _PROJECT_ROOT / "work"


def document_workbench_available() -> bool:
    """文档工作台插件是否真的可用（供 `capability` 判据使用）。"""
    try:
        from omnicrawler.services.document_facade import document_capability

        return bool((document_capability() or {}).get("available"))
    except Exception:  # noqa: BLE001 - 判定失败时按不可用处理
        return False


#: 未装文档工作台插件时跳过（用于依赖 pdf / convertx / document_ir 的测试）。
requires_document_workbench = pytest.mark.skipif(
    not document_workbench_available(),
    reason="document-workbench 插件未安装：该能力已迁出为可选插件",
)


def _unit_workspace(workspace: Path, checkout_work: Path, isolated_work: Path) -> Path:
    """Map only the checkout's work tree; leave explicit outside paths alone."""
    try:
        relative = workspace.resolve().relative_to(checkout_work)
    except ValueError:
        return workspace
    return isolated_work / relative


@pytest.fixture(autouse=True)
def _isolate_shared_workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Redirect repository-relative AppConfig workspaces; never remove a real directory."""
    from omnicrawler.core.config import AppConfig

    checkout_work = _WORK.resolve()
    isolated_work = tmp_path / "unit-workspace"
    original = AppConfig.__init__

    @wraps(original)
    def configured(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.workspace = _unit_workspace(self.workspace, checkout_work, isolated_work)

    monkeypatch.setattr(AppConfig, "__init__", configured)
