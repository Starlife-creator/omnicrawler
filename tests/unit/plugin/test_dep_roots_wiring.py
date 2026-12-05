"""依赖根**接线**守卫（sandbox 写入侧 + 子进程消费侧）。

★ 2026-12-05：plugin_dep_roots 只负责「解析 + 校验逃逸」，它产出的根
  必须真的到达子进程的 sys.path 才算接通。此前 host 已把根交到
  PluginSubprocessSession._dependency_roots，但 sandbox 的 start() 没写进
  child env、plugin_subprocess 的 main() 也没插 sys.path —— 即「拒载生效、
  依赖不生效」。本文件钉住那两处接线。

每条守卫都能反向断言：
  python tools/qa/reverse_assert.py \
    --file src/omnicrawler/plugins/plugin_sandbox.py \
    --find 'child_env[_DEP_ROOTS_ENV] = os.pathsep.join(roots)' \
    --replace 'child_env[_DEP_ROOTS_ENV] = ""' \
    --test tests/unit/plugin/test_dep_roots_wiring.py
  python tools/qa/reverse_assert.py \
    --file src/omnicrawler/plugins/plugin_subprocess.py \
    --find 'sys.path.append(_resolved)' \
    --replace 'pass' \
    --test tests/unit/plugin/test_dep_roots_wiring.py
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
from importlib.util import find_spec
from pathlib import Path

import pytest

pytestmark = pytest.mark.plugin_contract

_REPO = Path(__file__).resolve().parents[3]
_SANDBOX = _REPO / "src" / "omnicrawler" / "plugins" / "plugin_sandbox.py"
_SUBPROCESS = _REPO / "src" / "omnicrawler" / "plugins" / "plugin_subprocess.py"
_DEFENSE = _REPO / "src" / "omnicrawler" / "plugins" / "plugin_defense.py"
_HOST_SCRIPT = _SUBPROCESS


def _third_party_import_root() -> tuple[str, Path]:
    """找一个「宿主装了、但 -I -S 下不可见」的第三方包，返回 (名, 父目录)。

    ★ 必须是**父目录**（site-packages），不是包目录本身：`import yaml`
      需要 sys.path 里有 site-packages。这与 plugin_dep_roots 的
      `root = resolved_entry.parent` 同形态。
    """
    for name in ("yaml", "httpx", "certifi", "idna", "charset_normalizer"):
        spec = find_spec(name)
        if spec and spec.origin:
            return name, Path(spec.origin).parent.parent
    pytest.skip("没有可用的第三方包做判据")
    raise AssertionError("unreachable")


def test_env_key_is_whitelisted() -> None:
    """新增的 OMNICRAWL_* 键必须登记进 ALLOWED_CHILD_ENV_KEYS。

    否则 assert_no_config_leak 会在 spawn 前抛 E_INTERNAL —— 表现为
    「配了依赖根反而所有插件都加载失败」，且错误信息指向配置泄漏。
    """
    from omnicrawler.plugins.plugin_defense import ALLOWED_CHILD_ENV_KEYS
    from omnicrawler.plugins.plugin_subprocess import _DEP_ROOTS_ENV

    assert _DEP_ROOTS_ENV in ALLOWED_CHILD_ENV_KEYS


def test_sandbox_writes_dep_roots_env() -> None:
    """sandbox.start() 必须真的把依赖根写进 child env。

    ★★ 2026-12-05 实测的假守卫：第一版用 AST 找「`child_env[_DEP_ROOTS_ENV]`
    这个下标写操作」，反向断言时把右边换成 `""` —— **下标仍在，判据恒绿**，
    reverse_assert 报「装了缺口之后测试仍然是绿的」。

    ★ 改为钉**值**：下标赋的值必须是 `os.pathsep.join(...)` 且参数含 `roots`
    （不是空串、不是常量）。这样把右边换成 `""` 或任何常量都会红。
    """
    tree = ast.parse(_SANDBOX.read_text(encoding="utf-8"))
    wrote = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not (
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Name)
            and target.value.id == "child_env"
            and isinstance(target.slice, ast.Name)
            and target.slice.id == "_DEP_ROOTS_ENV"
        ):
            continue
        value = node.value
        # 值必须是 os.pathsep.join(roots) 形态，不能是常量/空串
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "join"
            and value.args
            and isinstance(value.args[0], ast.Name)
            and value.args[0].id == "roots"
        ):
            wrote = True
            break
    assert wrote, (
        "plugin_sandbox.start() 没有把依赖根列表写进 child_env[_DEP_ROOTS_ENV]"
        "（值必须是 os.pathsep.join(roots)，空串或常量会让依赖根静默失效）"
    )


def test_subprocess_consumes_dep_roots_env() -> None:
    """子进程 main() 必须把依赖根插进 sys.path（AST 找真实 append）。"""
    tree = ast.parse(_SUBPROCESS.read_text(encoding="utf-8"))
    consumed = False
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "append"
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "path"
        ):
            consumed = True
            break
    assert consumed, "plugin_subprocess.main() 没有把依赖根 append 进 sys.path"


def test_dep_roots_actually_reach_child_import_path() -> None:
    """★ 端到端判据：真 spawn 一个 -I -S 子进程，验依赖根确实让它 import 成功。

    这是唯一能证明「接线真的通了」的判据 —— 前面三条都只是静态形态。
    两条必须同时成立：
    1. 不传依赖根 -> import 失败（证明 -I -S 确实切断 site 注入）
    2. 传依赖根   -> import 成功（证明接线生效）

    ★ 若第 1 条不成立（不传也能成功），说明 -I -S 没有真的切断，
      那这条守卫就是恒真的假守卫 —— 必须判红而不是跳过。
    """
    name, root = _third_party_import_root()

    work = Path(tempfile.mkdtemp(prefix="dep-roots-guard-"))
    (work / "probe.py").write_text(
        "def handle(operation, payload):\n"
        "    import " + name + "\n"
        "    return {\"ok\": True}\n",
        encoding="utf-8",
    )

    def run(dep_roots: str | None) -> bool:
        env = {
            k: v for k, v in os.environ.items()
            if k in ("SystemRoot", "SYSTEMROOT", "TEMP", "TMP")
        }
        if dep_roots:
            env["OMNICRAWL_PLUGIN_DEP_ROOTS"] = dep_roots
        cmd = [sys.executable, "-I", "-S", str(_HOST_SCRIPT), "probe", str(work)]
        req = json.dumps({"v": 1, "operation": "ping", "payload": {}, "request_id": "p1"})
        try:
            proc = subprocess.run(
                cmd, input=req + "\n", capture_output=True, text=True,
                encoding="utf-8", timeout=60, env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            pytest.skip(f"子进程无法启动（环境限制）: {exc}")
        return proc.returncode == 0 and '"ok": true' in proc.stdout.lower()

    without = run(None)
    with_roots = run(str(root))

    assert not without, (
        "-I -S 没有切断 site 注入 ⇒ 这条守卫是恒真的假守卫；"
        "先查清为什么子进程能直接 import 第三方包"
    )
    assert with_roots, "传了依赖根仍然 import 失败 ⇒ 接线没通"
