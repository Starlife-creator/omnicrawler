"""OmniCrawler public SDK preview.

Only names exported here are public. ``stable`` APIs receive a deprecation period;
``preview`` APIs may evolve between minor releases. GUI/database internals are not exposed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..pipeline_ops.plan_compiler import TaskPlan, compile_task_plan, redact_plan_output
from ..pipeline_ops.task_ir import TaskIR
from ..pipeline_ops.task_spec import TaskSpec
from ..services.application_service import ApplicationService
from .data import ArtifactInfo, DatasetReader
from .protocols import CredentialProvider, Exporter, Extractor, Fetcher, Processor, Source

SDK_VERSION = "1.0-preview"
API_STABILITY = {
    "TaskSpec": "stable", "TaskIR": "stable", "TaskPlan": "stable",
    "validate": "stable", "compile": "stable", "run": "preview",
    "query": "preview", "sample": "preview", "replay_repair": "preview", "protocols": "preview",
    "render_builtin_method": "preview",
}


def render_builtin_method(template_id: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """Render a bundled method with the CLI/desktop contract without saving or running."""
    from ..services.template_receiver import render_builtin_method as render

    return render(template_id, parameters)


def validate(config_path: str | Path) -> dict[str, Any]:
    """Validate a YAML configuration file without executing it.

    Args:
        config_path: Path to the YAML configuration file.

    Returns:
        Validation result dict with ``ok``, ``errors``, ``warnings``, and ``plan_hash``.

    Raises:
        FileNotFoundError: If *config_path* does not exist.
        yaml.YAMLError: If the file is not valid YAML.

    Stability: stable
    """
    return ApplicationService(config_path).validate()


def compile(config_path: str | Path, *, capabilities: list[str] | None = None) -> dict[str, Any]:
    """Return a serialized :class:`TaskPlan` without running the task.

    Args:
        config_path: Path to the YAML configuration file.
        capabilities: Capabilities available in the target environment,
            e.g. ``["browser", "pdf"]``. Pass ``[]`` for no capabilities or
            ``None`` to skip the availability comparison. This does not
            detect which capabilities are installed.

    Returns:
        A plan mapping with ``ir``, ``estimates``, ``conflicts``, and ``plan_hash``.
        Missing capabilities are reported in ``conflicts``, not raised as
        exceptions. Inspect that list before treating the plan as runnable.

    Raises:
        FileNotFoundError: If the configuration file does not exist.
        ValueError: If the configuration cannot be parsed or fails validation.

    Stability: stable
    """
    # Public SDK output must carry the same secret redaction as the CLI.
    return redact_plan_output(ApplicationService(config_path).compile(available_capabilities=capabilities))


def sample(config_path: str | Path, *, pages: int = 3) -> dict[str, Any]:
    """Collect a small read-only sample and check the extraction rules.

    Inspect ``ok``, ``sample.decision`` and ``sample.preview``. Successful trials
    can be required by ``run(require_sample_match=True)``. No delivery is made.

    Stability: preview
    """
    return ApplicationService(config_path).sample(pages=pages)


def replay_repair(
    config_path: str | Path, *, evidence_path: str | Path, preview_path: str | Path, candidate_id: str,
) -> dict[str, Any]:
    """Replay one explicitly selected AI repair rule against local labeled snapshots.

    Use the original task, evidence and AI preview. A missing or ambiguous candidate
    or a mismatch with the recorded task, evidence, rule or comparison raises
    ValueError. No model is called and no change is applied. A "replayed" status
    means reproducible, not approved: inspect comparison["improves_safely"].

    Stability: preview
    """
    from ..services.repair_workflow import execute

    return execute(
        "replay", config_path=Path(config_path), evidence=Path(evidence_path),
        preview_path=Path(preview_path), candidate_id=candidate_id,
    )


def run(config_path: str | Path, *, resume: bool = False, require_sample_match: bool = False) -> dict[str, Any]:
    """Execute a crawl task defined by *config_path*.

    Args:
        config_path: Path to the YAML configuration file.
        resume: If *True*, attempt to resume a previously interrupted run
            using the seven-state recovery center.
        require_sample_match: If *True*, require a successful read-only sample
            of this exact configuration. Live content may subsequently change.
            S2.5.39：默认 False，与 CLI/GUI 入口语义一致。

    Returns:
        Run result dict with keys ``run_id`` (str), ``status`` (str),
        ``stats`` (dict), and ``records`` (int).

    Raises:
        RuntimeError: If the pipeline encounters a fatal error.
        ValueError: If *require_sample_match* is *True* and a current
            successful sample is missing.

    Stability: preview
    """
    return ApplicationService(config_path).run(resume=resume, require_sample_match=require_sample_match)


def query(config_path: str | Path) -> dict[str, Any]:
    """Query the status and results of the latest run for *config_path*.

    Args:
        config_path: Path to the YAML configuration file whose workspace
            should be queried.

    Returns:
        Dict with ``run`` and ``security``. The ``run`` entry has status
        ``not_started`` before the workspace has a database. Otherwise it
        contains ``latest_run`` and ``totals``.

    Stability: preview
    """
    return ApplicationService(config_path).query()


__all__ = [
    "API_STABILITY", "SDK_VERSION", "ApplicationService", "ArtifactInfo", "CredentialProvider", "DatasetReader", "Exporter", "Extractor",
    "Fetcher", "Processor", "Source", "TaskIR", "TaskPlan", "TaskSpec", "compile", "compile_task_plan",
    "query", "render_builtin_method", "replay_repair", "run", "sample", "validate",
]
