from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..core.config import AppConfig, resolve_pdf_template
from ..state import StateStore
from .provenance import pdf_input_dir, write_configured_pdf_source_manifest

EventCallback = Callable[[str, dict[str, Any]], None]
StopCallback = Callable[[], bool]


def validate_local_ocr_device(ocr: dict[str, Any]) -> None:
    """Do not let an explicit GPU request silently run the legacy Tesseract route."""
    if ocr.get("component") or str(ocr.get("backend", "")).strip().lower() != "tesseract":
        return
    device = ocr.get("device")
    if isinstance(device, str) and device.strip().lower().partition(":")[0] == "gpu":
        raise ValueError("已显式要求 GPU，但本机 Tesseract 工作台入口不支持 GPU；不会静默改用 CPU")


def ensure_pdf_project(config: AppConfig) -> tuple[Path, bool]:
    """创建一份持久化的 PDF 工作台配置，之后可独立调整和续跑。"""
    from ..services.document_facade import document_project

    with document_project(config):
        project_path, created, _input_dir = _resolve_pdf_project(config)
    return project_path, created


def _resolve_pdf_project(config: AppConfig, *, check_ocr_device: bool = False) -> tuple[Path, bool, Path]:
    # 第 2 批：经由 facade。
    from ..services.document_facade import ConfirmedConfigUnavailableError, create_project_config

    settings = config.section("processors").get("pdf", {})
    configured = str(settings.get("project_config", "")).strip()
    project_path = (
        config.resolve(configured)
        if configured
        else (config.workspace / "pdf" / "project.yaml").resolve()
    )
    if settings.get("require_confirmed_generation") is True and (not configured or not project_path.is_file()):
        raise ValueError("PDF 确认代须显式设置已存在的 processors.pdf.project_config")
    if project_path.is_file():
        # 审计（W6.4）：此前直接复用已存在的 project.yaml，**不校验内容** ⇒ 文件损坏时
        # PDF 阶段空跑或报晦涩错误。复用 pdfx 自己的加载器做 schema 级校验。
        try:
            # 条目 7 续：函数内惰性导入，宿主启动期不依赖 pdfx 可选组件。
            from ..services.document_facade import load_pdf_config as load_config

            project = load_config(project_path)
            project_input = Path(project.input_dir)
        except ConfirmedConfigUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 任何加载失败都给可执行的提示
            raise ValueError(
                f"PDF项目配置无法加载（请删除后重新生成）: {project_path}"
                f"（{type(exc).__name__}: {exc}）"
            ) from exc
        if check_ocr_device and not settings.get("skip_ocr", False):
            validate_local_ocr_device(project.ocr)
        return project_path, False, project_input
    if configured:
        raise FileNotFoundError(f"PDF项目配置不存在: {project_path}")

    template = resolve_pdf_template(config, settings.get("config", ""))
    pdf_input = pdf_input_dir(config)
    work = config.workspace / "pdf" / "work"
    output = config.workspace / "output" / "pdf"
    project_path.parent.mkdir(parents=True, exist_ok=True)
    path = create_project_config(
        template,
        project_path,
        project_name=f"{config.project_name}-PDF",
        input_dir=pdf_input,
        work_dir=work,
        output_dir=output,
        ocr_backend=str(
            settings.get("ocr_backend") or os.environ.get("PDFX_OCR_BACKEND", "none")
        ),
        ocr_component=str(settings.get("ocr_component", "")),
    )
    return path, True, pdf_input


def _document_count(directory: Path) -> int:
    # Match the workbench on suffix and file type (a file literally named ".pdf" has no suffix).
    candidates = directory.rglob("*.pdf", case_sensitive=False)
    return sum(1 for path in candidates if path.suffix and path.is_file())


def run_pdf_pipeline(
    config: AppConfig,
    state: StateStore,
    *,
    run_id: str | None = None,
    callback: EventCallback | None = None,
    should_stop: StopCallback | None = None,
) -> dict[str, Any]:
    from ..services.document_facade import document_project

    with document_project(config):
        return _run_project_pipeline(config, state, run_id=run_id, callback=callback, should_stop=should_stop)


def _run_project_pipeline(
    config: AppConfig, state: StateStore, *, run_id: str | None,
    callback: EventCallback | None, should_stop: StopCallback | None,
) -> dict[str, Any]:
    try:
        from ..services.document_facade import run_pdf_extraction as run_extraction
    except ImportError as exc:
        raise RuntimeError(
            "PDF处理依赖未安装；请执行 pip install -e '.[pdf]'"
        ) from exc

    settings = config.section("processors").get("pdf", {})
    pdf_input = pdf_input_dir(config)
    main_records = settings.get("main_records", "none") != "none"
    current_sources: list[dict[str, str]] = []
    manifest = write_configured_pdf_source_manifest(
        config, state, run_id=run_id, current_sources=current_sources if main_records else None,
    )
    if main_records and not state.rows(
        "SELECT 1 FROM run_artifacts WHERE run_id=? AND lower(local_path) LIKE '%.pdf' LIMIT 1", (run_id,)
    ):
        return {"enabled": True, "documents": 0, "source_manifest": manifest, "message": "本轮没有 PDF 附件"}
    if main_records and not current_sources:
        return {"enabled": True, "documents": 0, "source_manifest": manifest, "message": "本轮没有已验证的 PDF 附件"}
    documents = _document_count(pdf_input)
    if not documents:
        return {
            "enabled": True,
            "documents": 0,
            "source_manifest": manifest,
            "message": "未发现PDF附件",
        }

    project_path, created, project_input = _resolve_pdf_project(config, check_ocr_device=True)
    summary: dict[str, Any] = {
        "enabled": True,
        "documents": documents,
        "project_config": str(project_path),
        "project_created": created,
        "source_manifest": manifest,
    }
    if main_records:
        # Do not run an unrelated native project and then reject its outputs: it
        # might rewrite someone else's database/sidecars before the rejection.
        from ..services.document_facade import load_pdf_config

        project = load_pdf_config(project_path)
        if project_input.resolve() != pdf_input.resolve():
            return {**summary, "main_record_preflight": "independent_project_input"}
        if any(not Path(root).resolve().is_relative_to(config.workspace.resolve()) for root in
               (project.database, project.work_dir, project.output_dir)):
            return {**summary, "main_record_preflight": "independent_project_outputs"}
    if project_input != pdf_input:
        # An existing project is user-editable. Never rewrite its input or copy a
        # manifest over the user's documents; distinguish those from crawl output.
        summary["documents"] = _document_count(project_input)
        summary["message"] = (
            f"PDF 项目使用独立输入目录 {project_input}（PDF 文件数：{summary['documents']}）。"
            f"如需处理本次采集的附件及来源清单，请将该项目的 input_dir 设为 {pdf_input}。"
        )
    selection: dict[str, Any] = {"selected_sources": current_sources} if main_records else {}
    if main_records and settings.get("require_confirmed_generation") is True:
        if not run_id:
            raise ValueError("PDF 确认代需要本轮运行 ID")
        selection.update(confirm_generation=True, host_run_id=run_id)
    # Multiple source receipts may point to one file. Count before handing
    # the selection to the workbench, but only use it for a negotiated batch.
    selected_files = len({Path(item["file_path"]) for item in current_sources})
    result = run_extraction(
        project_path,
        auto_prepare=True,
        run_ocr=not settings.get("skip_ocr", False),
        callback=callback,
        should_stop=should_stop,
        **selection,
    )
    summary["result"] = result
    if main_records and isinstance(result, dict) and result.get("input_selection") == "current_verified_batch":
        summary["documents"] = selected_files
    return summary
