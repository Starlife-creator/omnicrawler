"""One host-owned, offline wheel operation. Its arguments are data, never module or function names."""
from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .component_runner import WheelPackSpec

OPERATION = "extract.article/v1"
MAX_HTML = 2 * 1024 * 1024
MAX_TEXT = 1024 * 1024


def article_invocation(
    spec: WheelPackSpec, command: list[str], env: dict[str, str],
) -> tuple[list[str], dict[str, str]]:
    if (spec.name != "extract-article" or spec.engine != "generic"
            or spec.entry != spec.site_packages / "trafilatura" / "__init__.py"):
        raise ValueError("正文业务调用与已装配的组件入口不匹配")
    # No credentials, proxies, ambient Python search paths, or caller-controlled CWD.
    keep = ("SystemRoot", "WINDIR", "SYSTEMROOT", "LD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH",
            "OMNICRAWL_COMPONENT_ROOT", "OMNICRAWL_COMPONENT_SITE_PACKAGES", "OMNICRAWL_COMPONENT_ENTRY",
            "OMNICRAWL_COMPONENT_ENGINE")
    child = {k: env[k] for k in keep if k in env}
    child.update(OMNICRAWL_COMPONENT_OPERATION=OPERATION, PYTHONIOENCODING="utf-8", PYTHONUTF8="1",
                 PYTHONDONTWRITEBYTECODE="1", HOME=str(spec.component_root), TMP=str(spec.component_root),
                 TEMP=str(spec.component_root))
    if len(command) == 3 and command[1] == "-m":
        # Same trusted worker, same JSON transport, but no user/system site or CWD.
        # A frozen launcher continues through its registered internal worker command.
        host_src = str(Path(__file__).resolve().parents[2])
        command = [command[0], "-I", "-S", "-B", "-X", "utf8", "-c",
                   "import runpy,sys;sys.path.insert(0,sys.argv[1]);"
                   "runpy.run_module('omnicrawler.services.component_worker',run_name='__main__')", host_src]
    return command, child


def extract_local_article(module_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Worker child only: a pre-fetched HTML string, not a URL, shell, or filename."""
    html = payload.get("html")
    if set(payload) != {"html"} or module_name != "trafilatura" or not isinstance(html, str):
        raise ValueError("正文组件只接受 HTML 文本")
    raw = html.encode("utf-8")
    if not raw or len(raw) > MAX_HTML or not html.lstrip().startswith("<"):
        raise ValueError("正文组件需要不超过 2 MiB 的 HTML，不接受 URL 或路径")

    def offline(event: str, _args: tuple[Any, ...]) -> None:
        if event.startswith("socket.") or event in {"subprocess.Popen", "os.system", "os.posix_spawn"}:
            raise PermissionError("正文提取只处理已取得的 HTML，不允许联网或执行外部命令")

    sys.addaudithook(offline)
    import trafilatura
    from lxml import html as lxml_html

    root = Path(os.environ["OMNICRAWL_COMPONENT_SITE_PACKAGES"]).resolve()
    if Path(trafilatura.__file__).resolve() != root / "trafilatura" / "__init__.py":
        raise ValueError("实际加载的正文提取库不属于本组件")
    # Give the library an already parsed tree. Neither file names nor remote
    # resources are accepted as the document to parse.
    tree = lxml_html.fromstring(raw, parser=lxml_html.HTMLParser(encoding="utf-8", no_network=True))
    body = trafilatura.extract(tree, output_format="txt", include_comments=False, favor_precision=True)
    if not isinstance(body, str) or not body.strip():
        raise ValueError("未识别到正文；不能将此页面标为成功的空结果")
    text = body.strip()
    if len(text.encode("utf-8")) > MAX_TEXT:
        raise ValueError("正文结果超过 1 MiB 限制（未截断交付）")
    return {"ok": True, "operation": OPERATION, "input_sha256": hashlib.sha256(raw).hexdigest(), "text": text}
