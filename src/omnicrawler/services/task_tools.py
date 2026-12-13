"""GUI task actions reuse production services and bind the saved configuration."""

from __future__ import annotations

import hashlib
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.config import load_config


@dataclass(frozen=True)
class TaskAction:
    name: str
    config_path: Path
    config_sha256: str
    arguments: dict[str, Any]


def formal_destination(name: str) -> Path:
    """Bind the local file choice, never look up a network share from an input field."""
    target = Path(name)
    if (not target.is_absolute() or name.startswith(("//", "\\\\")) or target.drive.startswith("\\\\")
            or target.resolve() != target or not target.parent.is_dir()):
        raise ValueError("请选择本机新文件")
    return target


@dataclass(frozen=True, repr=False)
class _FormalMethod:
    """Only publish a checked method after the dialog accepts this worker's result."""
    action: TaskAction
    target: Path
    payload: bytes
    bindings: list[str]

    def save(self) -> None:
        from ..commands.init_project import _create_once

        if (formal_destination(self.action.arguments["fields"]["output"]) != self.target
                or hashlib.sha256(self.action.config_path.read_bytes()).hexdigest() != self.action.config_sha256):
            raise ValueError("任务或目标位置已变化")
        _create_once(self.target, self.payload)


def _prepare_formal(action: TaskAction) -> _FormalMethod:
    from ..templates.formal_capture import load_public_config, prepare_formal
    from ..templates.formal_scope import _RejectedError

    args = action.arguments
    fields = args.get("fields")
    if (args.get("confirmed") is not True or not isinstance(fields, dict)
            or fields.get("proof") or not fields.get("run_id")
            or set(fields) != {"output", "template_id", "run_id", "proof"}):
        raise ValueError("请仅选择正式运行 ID 并确认另存")
    try:
        output = formal_destination(fields["output"])
        if output != args.get("target"):
            raise ValueError("另存目录不可用")
        payload, bindings = prepare_formal(load_public_config(action.config_path), fields["run_id"], output,
                                           template_id=fields["template_id"])
    except _RejectedError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise ValueError("无法核对正式任务、模板标识或目标文件，请检查后重试") from None
    return _FormalMethod(action, args["target"], payload, bindings)


def repair_binding(evidence: Path, candidate: Path) -> tuple[str, tuple[bytes, bytes]]:
    digest = hashlib.sha256()
    payloads = []
    for path in (evidence, candidate):
        with path.open("rb") as handle:
            payload = handle.read(2 * 1024**2 + 1)
        if len(payload) > 2 * 1024**2:
            raise ValueError("修复输入超过大小限制")
        digest.update(str(path.resolve()).encode())
        digest.update(payload)
        payloads.append(payload)
    return digest.hexdigest(), (payloads[0], payloads[1])


def repair_replay_arguments(evidence: str, preview_path: str, candidate_id: str) -> dict[str, str]:
    """Bind an explicit local replay selection, never an approval to apply a candidate."""
    if not all(isinstance(value, str) and value.strip() for value in (evidence, preview_path, candidate_id)):
        raise ValueError("请选择独立快照证据、原预览文件并填写候选编号")
    paths = (Path(evidence), Path(preview_path))
    for path in paths:
        if not path.is_absolute() or str(path).startswith(("//", "\\\\")) or path.drive.startswith("\\\\"):
            raise ValueError("请选择本机文件")
    if any(path.resolve() != path or not path.is_file() for path in paths):
        raise ValueError("请选择本机文件")
    binding, _ = repair_binding(*paths)
    digest = hashlib.sha256(f"replay:{candidate_id}:{binding}".encode()).hexdigest()
    return {"evidence": evidence, "preview_path": preview_path, "candidate_id": candidate_id,
            "replay_digest": digest}


def _manifest_digest(path: Path) -> str:
    with path.open("rb") as handle:
        payload = handle.read(2 * 1024**2 + 1)
    if len(payload) > 2 * 1024**2:
        raise ValueError("交付清单超过大小限制")
    return hashlib.sha256(payload).hexdigest()


def execute(action: TaskAction) -> dict[str, Any]:
    if hashlib.sha256(action.config_path.read_bytes()).hexdigest() != action.config_sha256:
        raise ValueError("已保存配置已变化，请重新打开任务工具")
    args = action.arguments
    if action.name == "onboarding":
        from .getting_started import progress

        return progress(load_config(action.config_path))
    if action.name == "browser:probe":
        from .browser_diagnostics import probe

        return probe(load_config(action.config_path))
    if action.name.startswith("references:"):
        from . import workspace_references

        path = Path(str(args.get("config") or action.config_path))
        if action.name == "references:inspect":
            return workspace_references.inspect(path)
        values = (path, str(args.get("field", "")), Path(str(args.get("source", ""))), str(args.get("mode", "copy")))
        if action.name == "references:preview":
            return workspace_references.preview(*values)
        if action.name == "references:apply" and args.get("confirmed") is True:
            return workspace_references.apply(*values, binding=str(args.get("binding", "")))
        raise ValueError("请预览并确认引用修复")
    if action.name.startswith("components:"):
        from .component_tools import execute as component_action
        return component_action(action.name.partition(":")[2], args)
    if action.name.startswith("workspace:"):
        from ..commands.workspace import execute as workspace_action
        operation = action.name.partition(":")[2]
        if operation == "import" and args.get("confirmed") is not True:
            raise ValueError("请确认工作区包和新的导入目录")
        return workspace_action(str(action.config_path), operation, target=str(args.get("target", "")),
                                destination=str(args.get("destination", "")), kind=str(args.get("kind", "full")))
    if action.name.startswith("notifications:"):
        from .record_notifications import dispatch, report
        config = load_config(action.config_path)
        if action.name == "notifications:retry":
            if args.get("confirmed") is not True:
                raise ValueError("请确认补发明确选中的通知")
            return dispatch(config, force=True, event_ids=set(args.get("event_ids", [])))
        return report(config)
    if action.name == "workflow":
        from .workflow_diagnostics import describe
        return describe(load_config(action.config_path), run_id=str(args.get("run_id", "")))
    if action.name == "replay":
        from ..state import StateStore
        from .replay import replay_field
        from .workflow_diagnostics import read_runtime
        config = load_config(action.config_path)
        run_id, field_name = str(args.get("run_id", "")), str(args.get("field", ""))
        if not run_id or not field_name:
            raise ValueError("请选择运行并填写字段名")
        if read_runtime(config, run_id=run_id).get("run_id") != run_id:
            raise ValueError("运行记录不可用")
        with StateStore(config.workspace / "state.sqlite3") as state:
            result = replay_field(run_id, field_name, store=state)
        return {**result, "historical_content": True, "candidate_only": True}
    if action.name == "capture:formal":
        return {"method": _prepare_formal(action)}
    if action.name == "capture":
        from ..templates.capture import capture
        return capture(load_config(action.config_path), Path(args["proof"]), Path(args["output"]),
                       template_id=args["template_id"])
    if action.name in {"sources", "analyze"}:
        from . import archive_analysis
        manifest = Path(args["manifest"])
        if action.name == "sources":
            before = _manifest_digest(manifest)
            sources = archive_analysis.read_sources(manifest)
            if _manifest_digest(manifest) != before:
                raise ValueError("交付清单已变化，请重新读取")
            return {"sources": sources, "manifest_sha256": before}
        if _manifest_digest(manifest) != args.get("manifest_sha256"):
            raise ValueError("交付清单已变化，请重新选择文档")
        if not isinstance(args.get("selected_ids"), list) or not args["selected_ids"]:
            raise ValueError("必须明确选择分析文档")
        return archive_analysis.execute(manifest, Path(args["output"]), config_path=action.config_path,
                                        use_ai=args.get("use_ai") is True, selected_ids=args["selected_ids"])
    if action.name in {"coverage", "retry-discovery"}:
        from ..commands.recovery import execute as recover

        if action.name == "coverage":
            return recover(str(action.config_path), "coverage", limit=100,
                           run_id=args.get("run_id") or None, offset=int(args.get("offset", 0)))
        if args.get("confirmed") is not True or not args.get("fingerprints"):
            raise ValueError("必须明确选择发现清单中的父页面并确认")
        return recover(str(action.config_path), "retry-discovery",
                       fingerprints=args["fingerprints"], run_id=args.get("run_id") or None)
    if action.name in {"failures", "retry"}:
        from ..commands.recovery import execute as recover
        if action.name == "failures":
            return recover(str(action.config_path), "failures", limit=1000)
        if args.get("confirmed") is not True or not args.get("fingerprints"):
            raise ValueError("必须选择失败请求并确认重试")
        return recover(str(action.config_path), "retry-failed", fingerprints=args["fingerprints"])
    if action.name.startswith("repair:"):
        from .repair_workflow import execute as repair
        operation = action.name.partition(":")[2]
        if operation == "replay":
            if (set(args) != {"evidence", "preview_path", "candidate_id", "replay_digest"}
                    or args != repair_replay_arguments(args["evidence"], args["preview_path"], args["candidate_id"])):
                raise ValueError("复跑输入已变化，请重新核对")
            return repair("replay", config_path=action.config_path, evidence=Path(args["evidence"]),
                          preview_path=Path(args["preview_path"]), candidate_id=args["candidate_id"])
        if operation in {"apply", "rollback", "observe"} and args.get("confirmed") is not True:
            raise ValueError("修改配置前需要确认")
        if operation in {"preview", "apply"}:
            binding, payloads = repair_binding(Path(args["evidence"]), Path(args["candidate"]))
            if binding != args.get("preview_binding"):
                raise ValueError("证据或候选已变化，请重新预览")
            # Compare and publish from the exact reviewed bytes, even if the
            # original files are edited while the worker is running.
            with tempfile.TemporaryDirectory(prefix="omnicrawler-repair-") as folder:
                evidence, candidate = Path(folder) / "evidence.json", Path(folder) / "candidate.json"
                evidence.write_bytes(payloads[0])
                candidate.write_bytes(payloads[1])
                result = repair(operation, config_path=action.config_path, evidence=evidence, candidate_path=candidate)
            return {**result, "preview_binding": binding}
        return repair(operation, config_path=action.config_path,
                      evidence=Path(args["evidence"]) if args.get("evidence") else None,
                      candidate_path=Path(args["candidate"]) if args.get("candidate") else None)
    raise ValueError("不支持的任务工具操作")
