"""Audit should never turn backend connectivity or a default prediction into strict proof."""
from __future__ import annotations
import __future__

import ast
import json
from pathlib import Path
from types import SimpleNamespace


def test_ping_and_default_launch_prediction_are_not_active_sandbox_proof():
    source = Path(__file__).resolve().parents[3] / "src/omnicrawler/plugins/plugin_audit.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    functions = {"probe_sandbox_backend", "generate_environment_report"}
    fields = {"REPORT_SCHEMA_VERSION", "REPORT_FIELD_WHITELIST"}
    nodes = [
        node for node in tree.body
        if (isinstance(node, ast.FunctionDef) and node.name in functions)
        or (isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id in fields for target in node.targets
        ))
    ]
    assert len(nodes) == 4

    class MemoryPath:
        def __init__(self, value):
            self.value = value

        def __truediv__(self, child):
            return MemoryPath(self.value + "/" + child)

        def __str__(self):
            return self.value

        def write_text(self, text, *, encoding):
            assert text.startswith("def handle") and encoding == "utf-8"

    calls = []

    def fake_run(argv, **options):
        assert argv == ["inert-host", "probe", "memory-probe"]
        assert json.loads(options["input"])["operation"] == "ping"
        assert options["env"] == {"OMNICRAWL_OWNED_SENTINEL": "kept",
                                  "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        calls.append("synthetic-ping")
        return SimpleNamespace(returncode=0, stdout='{"ok": true}', stderr="")

    backend = SimpleNamespace(
        backend_name=lambda: "inert", resolve_backend_command=lambda: (["inert-host"], 1),
        is_frozen=lambda: False,
    )
    state = SimpleNamespace(mode="refuse")

    def probe():
        return SimpleNamespace(
            backend="landlock" if state.mode == "os" else "none",
            available=state.mode == "os", detail="synthetic prerequisite", supported_range=True,
        )

    def decide(*, probe):
        if state.mode == "unknown":
            raise RuntimeError("synthetic unknown")
        verdict = (
            "OS 沙箱启用: landlock" if state.mode == "os"
            else "E_UNSUPPORTED_ENV: missing strict prerequisite"
        )
        return state.mode, verdict

    os_policy = SimpleNamespace(probe_os_sandbox=probe, resolve_sandbox_mode=decide)
    runtime = SimpleNamespace(
        system=lambda: "inert", version=lambda: "inert", release=lambda: "inert", python_version=lambda: "inert",
    )
    imports = {
        (".", 1): SimpleNamespace(plugin_backend=backend, plugin_os_sandbox=os_policy),
        ("_version", 2): SimpleNamespace(__version__="0.0-test"),
        ("json", 0): json, ("subprocess", 0): SimpleNamespace(run=fake_run),
        ("os", 0): SimpleNamespace(environ={"OMNICRAWL_OWNED_SENTINEL": "kept",
                                            "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp936"}),
        ("tempfile", 0): SimpleNamespace(mkdtemp=lambda **_: "memory-probe"),
        ("shutil", 0): SimpleNamespace(rmtree=lambda path, **_: str(path) == "memory-probe"),
        ("platform", 0): runtime,
    }

    def fake_import(name, _globals=None, _locals=None, _fromlist=(), level=0):
        return imports[name or ".", level]

    namespace = {"Path": MemoryPath, "__builtins__": {**vars(__import__("builtins")), "__import__": fake_import}}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec",
                 flags=__future__.annotations.compiler_flag), namespace)
    ping = namespace["probe_sandbox_backend"]()
    assert set(ping) == {"backend", "ok", "detail"} and ping["ok"] is True
    assert "subprocess 往返正常" in ping["detail"]
    assert "未验证严格 OS 隔离" in ping["detail"]
    assert calls == ["synthetic-ping"]

    report = namespace["generate_environment_report"]
    blocked = report()
    assert blocked.startswith("```report_schema: 1")
    assert "| sandbox_available | False |" in blocked
    assert "默认配置启动预判: refuse" in blocked and "E_UNSUPPORTED_ENV" in blocked
    assert "未启动插件，未验证严格 OS 隔离" in blocked

    state.mode = "os"
    eligible = report()
    assert "| sandbox_available | True |" in eligible
    assert "默认配置启动预判: os" in eligible and "未启动插件，未验证严格 OS 隔离" in eligible
    assert "OS 沙箱启用" not in eligible

    state.mode = "unknown"
    assert "默认配置启动预判: 无法取得（RuntimeError）" in report()
    assert calls == ["synthetic-ping"]
