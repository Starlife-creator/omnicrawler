from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.utils import atomic_write_text
from ..pipeline_ops.plan_compiler import redact_plan_output
from ..security.security_audit import scan_config_text
from ..services.application_service import ApplicationService


def execute(config: str, *, compare: str = "", output: str = "") -> dict[str, Any]:
    service = ApplicationService(config)
    result = service.diff(compare) if compare else service.compile()
    # ★ 2026-12-03：**stdout 也要脱敏**。此前只有 `--output` 那条路径会脱，
    #   而直接打印的 `ir.source.seeds` / `config.source.seeds` 会含种子 URL 里的密码。
    #   实测：带凭据的种子 ⇒ `plan --json` 的 stdout 里 3 处明文。
    result = redact_plan_output(result)
    if output:
        target = Path(output).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        # S2.2.4：导出前脱敏（按敏感键名掩码）+ 明文凭据扫描复核，命中即拒绝
        # ★ 同一个脱敏：此前这里只按 key 名脱敏，而种子 URL 里的凭据
        #   不在 key 名里 ⇒ 扫描命中 ⇒ 整个 `--output` 被拒绝（fail-closed，但用户无路可走）。
        redacted = redact_plan_output(result)
        import yaml

        text = yaml.safe_dump(redacted, allow_unicode=True, sort_keys=False)
        report = scan_config_text(text)
        if not report["ok"]:
            lines = "、".join(str(item["line"]) for item in report["findings"])
            raise ValueError(
                f"plan 输出包含 {len(report['findings'])} 处未脱敏明文凭据（第 {lines} 行），"
                "已拒绝写入；请改用 secret:// 引用或环境变量。"
            )
        atomic_write_text(target, json.dumps(redacted, ensure_ascii=False, indent=2))
        result["output"] = str(target)
    return result
