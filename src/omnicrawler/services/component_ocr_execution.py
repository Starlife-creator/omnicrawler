"""Host side of the signed ocr-file-v1 protocol; never call back into the PDF plugin."""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from ..core.runtime_paths import portable_data_root
from .component_runtime import leased_ocr_runtime

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_PNG_BYTES = 20 * 1024 * 1024
_MAX_RESULT = 1024 * 1024


def _ocr_scratch_root() -> Path:
    """Place user documents in the configured writable data area, not a package or system TEMP."""
    base = portable_data_root().resolve()
    for segment in (".omnicrawler", "cache", "ocr-jobs"):
        base = base / segment
        if base.is_symlink() or base.is_junction():
            raise ValueError("OCR运行时数据目录不能经过链接")
        try:
            base.mkdir(mode=0o700, exist_ok=True)
        except OSError as exc:
            raise ValueError("OCR运行时数据目录不可写，请检查应用的数据位置") from exc
    return base


def recognize_component_png(component: str, engine: str, png: bytes, lang: str) -> dict[str, Any]:
    """Verify and lease one native executable for the whole request, including reading its reply."""
    if not png.startswith(PNG_MAGIC) or len(png) > MAX_PNG_BYTES:
        raise ValueError("OCR组件只接收大小受限的 PNG 输入")
    if len(lang) > 128:
        raise ValueError("OCR语言参数过长")
    digest = hashlib.sha256(png).hexdigest()
    with leased_ocr_runtime(component, engine=engine) as runtime, tempfile.TemporaryDirectory(
        prefix="omnicrawler-ocr-", dir=_ocr_scratch_root()
    ) as temporary:
        work = Path(temporary)
        (work / "input.png").write_bytes(png)
        request = work / "request.json"
        request.write_text(json.dumps({"format": 1, "engine": engine, "lang": lang,
                                     "input": "input.png", "input_sha256": digest}), encoding="utf-8")
        result = work / "result.json"
        # No inherited credentials, proxies, Python paths or freezer DLL paths.
        environment = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
        environment.update(TMP=temporary, TEMP=temporary, OMNICRAWLER_COMPONENT_OFFLINE="1")
        try:
            process = subprocess.run(
                [str(runtime.executable), "--request", str(request), "--result", str(result), "--offline"],
                cwd=work, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("OCR组件无法启动或识别超时；请检查离线模型、运行库及应用数据目录的写入权限") from exc
        if process.returncode:
            raise ValueError(f"OCR组件执行失败，退出码 {process.returncode}；请检查离线模型、运行库及应用数据目录的写入权限")
        if result.is_symlink() or result.is_junction() or not result.is_file():
            raise ValueError("OCR组件未提供普通结果文件")
        with result.open("rb") as stream:
            raw = stream.read(_MAX_RESULT + 1)
        if len(raw) > _MAX_RESULT:
            raise ValueError("OCR组件结果超过大小限制")
        response = json.loads(raw.decode("utf-8"))
        if (not isinstance(response, dict) or type(response.get("format")) is not int
                or response["format"] != 1 or response.get("input_sha256") != digest):
            raise ValueError("OCR组件结果与输入或协议不匹配")
        text, confidence = response.get("text"), response.get("confidence")
        if not isinstance(text, str):
            raise ValueError("OCR组件结果文本无效")
        if confidence is not None and (type(confidence) not in (int, float)
                                       or not 0 <= confidence <= 1 or not math.isfinite(confidence)):
            raise ValueError("OCR组件结果置信度无效")
        return {"text": text, "confidence": confidence, "engine": engine,
                "component": component, "version": runtime.version}
