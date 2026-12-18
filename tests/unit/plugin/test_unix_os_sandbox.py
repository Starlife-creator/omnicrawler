"""Unix enforcement semantics and real-kernel/Seatbelt smoke coverage."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path

import pytest

from omnicrawler.plugins import plugin_unix_enforcement as enforcement


def test_landlock_v1_uses_short_native_abi(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, tuple[Path, ...], tuple[Path, ...]]] = []
    class _Libc:
        syscall = type("Call", (), {})()
    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: _Libc())
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(enforcement, "_landlock_abi", lambda libc: 5)
    monkeypatch.setattr(
        enforcement, "_native_landlock",
        lambda handled, read_paths, write_paths: calls.append(
            (handled, tuple(read_paths), tuple(write_paths))
        ),
    )
    assert enforcement._LANDLOCK_ACCESS_V1 == 0x1FFF
    enforcement._landlock(
        enforcement._LANDLOCK_ACCESS_V1 | (1 << 13), (Path("plugin"),), (Path("scope"),)
    )
    assert calls == [(0x1FFF, (Path("plugin"),), (Path("scope"),))]


def test_landlock_grants_only_declared_temp_scope(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The generic host temp root is never recursively authorized for a plugin."""
    calls: list[tuple[tuple[Path, ...], tuple[Path, ...]]] = []
    scope = tmp_path / "plugin-scope"
    scope.mkdir()
    host_temp = tmp_path / "host-temp"
    host_temp.mkdir()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        enforcement,
        "_standard_library_roots",
        lambda: (tmp_path / "stdlib",),
    )
    monkeypatch.setenv("OMNICRAWL_PLUGIN_RUNTIME_READ_ROOTS", str(host_temp))
    monkeypatch.setattr(enforcement, "_linux_runtime_roots", lambda: ())
    monkeypatch.setattr(
        enforcement,
        "_landlock",
        lambda access, read_paths, write_paths: calls.append(
            (tuple(read_paths), tuple(write_paths))
        ),
    )
    monkeypatch.setenv("OMNICRAWL_PLUGIN_RUNTIME_ROOTS", str(scope))
    assert enforcement.apply_linux(plugin_root=tmp_path / "plugin") == "landlock"
    read_paths, write_paths = calls[0]
    assert host_temp in read_paths
    assert scope not in read_paths
    assert write_paths == (scope,)


def test_darwin_profile_grants_only_declared_temp_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scope = tmp_path / "plugin-scope"
    scope.mkdir()
    host_temp = tmp_path / "host-temp"
    host_temp.mkdir()
    monkeypatch.setattr(enforcement, "_standard_library_roots", lambda: (host_temp,))
    monkeypatch.setattr(enforcement, "_macos_runtime_roots", lambda: ())
    monkeypatch.setattr(enforcement.sys, "executable", str(tmp_path / "python"))
    monkeypatch.setenv("OMNICRAWL_PLUGIN_RUNTIME_ROOTS", str(scope))
    profile = enforcement.darwin_profile(plugin_root=tmp_path / "plugin")
    assert f"(subpath {enforcement._quote(scope)})" in profile
    assert f"(subpath {enforcement._quote(host_temp)})" in profile
    assert '(subpath "/private/var/folders")' not in profile
    assert '(deny default)' in profile


def test_native_landlock_requires_working_toolchain() -> None:
    """A successful compile would sandbox the caller; isolate this probe in a child.

    ★ 2026-11-30：本用例要求「有一个**可写的临时根**」才能走到「编译器失败」
    那一支 —— `_helper_build_dir()` 找不到可写临时目录时会先抛
    `E_UNSUPPORTED_ENV`，于是断言 `"native Landlock shim compilation failed"`
    必然落空。那是**环境缺能力**，不是代码缺陷（生产环境本就有可写临时目录，
    CI 上此用例正常通过）。按本仓纪律 skip 而不是改断言。
    """
    import subprocess

    # 判据 = 「**在本用例那个子进程里**真的能建出 shim 的构建目录」。
    #
    # 为什么必须在同样的 `-I -S` 子进程里问，而不是在当前进程里调一次：
    # 当前进程可能带着 `PYTHONPATH` / site 定制，建目录的行为会与 `-I -S` 子进程
    # **不同**。2026-11-30 实测就是这种情况 —— 父进程建得成、子进程报
    # `E_UNSUPPORTED_ENV`，于是「跳过」判断失误、用例仍然红。
    readiness = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1])))
from plugin_unix_enforcement import _helper_build_dir
try:
    _helper_build_dir()
except RuntimeError:
    raise SystemExit(3)
raise SystemExit(0)
"""
    probed = subprocess.run(
        [enforcement.sys.executable, "-I", "-S", "-c", readiness,
         str(Path(enforcement.__file__).resolve().parent)],
        cwd=Path(enforcement.__file__).resolve().parent,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        env={key: value for key, value in os.environ.items()
             if key not in {"PYTHONHOME", "PYTHONPATH", "OMNICRAWL_LANDLOCK_HELPER"}},
    )
    if probed.returncode == 3:
        pytest.skip("没有可写的临时根：无法走到「编译器失败」分支（环境限制）")

    probe = """
import subprocess, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1])))
from plugin_unix_enforcement import _native_landlock
subprocess.run = lambda *args, **kwargs: subprocess.CompletedProcess(
    args[0], 1, "", "compiler unavailable"
)
try:
    _native_landlock(0x1FFF, (), ())
except RuntimeError as error:
    assert "native Landlock shim compilation failed" in str(error), error
else:
    raise AssertionError("compiler failure was not propagated")
"""
    completed = subprocess.run(
        [enforcement.sys.executable, "-I", "-S", "-c", probe,
         str(Path(enforcement.__file__).resolve().parent)],
        cwd=Path(enforcement.__file__).resolve().parent,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        env={key: value for key, value in os.environ.items()
             if key not in {"PYTHONHOME", "PYTHONPATH", "OMNICRAWL_LANDLOCK_HELPER"}},
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize(
    ("abi", "seccomp", "available"),
    [(-1, 0, False), (1, 0, False), (2, 0, False), (3, 0, False),
     (4, -1, False), (4, 0, True), (5, 2, True)],
)
def test_linux_capability_checks_landlock_and_seccomp(
    monkeypatch: pytest.MonkeyPatch, abi: int, seccomp: int, available: bool,
) -> None:
    from types import SimpleNamespace

    from omnicrawler.plugins import plugin_os_sandbox as sandbox

    monkeypatch.setattr(sys, "platform", "linux")
    class _Libc:
        def __init__(self) -> None:
            self.syscall = self
            self.argtypes: list[object] = []

        def __call__(self, *args: object) -> int:
            return 0

    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: _Libc())
    monkeypatch.setattr(
        os, "uname", lambda: SimpleNamespace(release="6.18.64", machine="x86_64"), raising=False,
    )
    monkeypatch.setattr(enforcement, "_landlock_abi", lambda libc: abi)
    queries: list[int] = []

    def read_seccomp(libc: object, option: int, arg2: int = 0) -> int:
        queries.append(option)
        return seccomp

    monkeypatch.setattr(enforcement, "_prctl", read_seccomp)
    assert enforcement.linux_capability() is available
    probe = sandbox._probe_linux()
    assert probe.available is available
    assert probe.backend == ("landlock" if available else "none")
    assert "未启动插件" in probe.detail
    assert str(enforcement.LANDLOCK_NETWORK_MIN_ABI) in probe.detail
    assert sandbox.resolve_sandbox_mode(probe=probe)[0] == ("os" if available else "refuse")
    assert queries == ([21, 21] if abi >= 4 else [])


@pytest.mark.parametrize(("abi", "enforces"), [(3, False), (4, True)])
def test_linux_enforcer_uses_same_network_abi_boundary(
    monkeypatch: pytest.MonkeyPatch, abi: int, enforces: bool,
) -> None:
    class _Libc:
        syscall = type("Call", (), {})()

    calls: list[int] = []
    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: _Libc())
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(enforcement, "_landlock_abi", lambda libc: abi)
    monkeypatch.setattr(enforcement, "_native_landlock", lambda handled, read_paths, write_paths: calls.append(handled))
    if enforces:
        enforcement._landlock(enforcement._LANDLOCK_ACCESS_V1, (), ())
        assert calls == [enforcement._LANDLOCK_ACCESS_V1]
    else:
        with pytest.raises(OSError, match=r"ABI >= 4"):
            enforcement._landlock(enforcement._LANDLOCK_ACCESS_V1, (), ())
        assert calls == []


def test_linux_does_not_install_on_other_platforms(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(RuntimeError, match="E_UNSUPPORTED_ENV"):
        enforcement.apply_linux(plugin_root=Path("."))


def test_parent_compiled_helper_is_loaded_without_compiling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The confined child loads only the explicitly supplied parent-built shim."""
    helper_path = tmp_path / "omnicrawler_landlock.so"
    helper_path.write_bytes(b"compiled by the trusted parent")
    import importlib.util
    import subprocess
    from types import SimpleNamespace
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("compiled in child"))
    monkeypatch.setenv("OMNICRAWL_LANDLOCK_HELPER", str(helper_path))
    monkeypatch.setattr(enforcement, "_native_module", None, raising=False)
    loaded: list[Path] = []

    class Loader:
        path = str(helper_path)

        @staticmethod
        def create_module(spec: object) -> object:
            return SimpleNamespace(__file__=str(helper_path))

        @staticmethod
        def exec_module(module: object) -> None:
            loaded.append(Path(module.__file__))

    monkeypatch.setattr(
        importlib.util,
        "spec_from_file_location",
        lambda name, path: importlib.machinery.ModuleSpec(name, Loader()),
        raising=False,
    )
    assert Path(enforcement._native_helper().__file__) == helper_path
    assert loaded == [helper_path]


def test_linux_passes_verified_entry_and_runtime_roots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[tuple[Path, ...], tuple[Path, ...]]] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        enforcement,
        "_landlock",
        lambda access, read_paths, write_paths: calls.append(
            (tuple(read_paths), tuple(write_paths))
        ),
    )
    monkeypatch.setattr(
        enforcement, "_standard_library_roots", lambda: (tmp_path / "stdlib",)
    )
    monkeypatch.setattr(enforcement, "_linux_runtime_roots", lambda: ())
    root = tmp_path / "plugin"
    verified = tmp_path / "verified"
    assert enforcement.apply_linux(plugin_root=root, verified_entry_dir=verified) == "landlock"
    read_paths, _write_paths = calls[0]
    assert root in read_paths and verified in read_paths


def test_landlock_failures_are_not_silently_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(enforcement, "_landlock", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("denied")))
    with pytest.raises(OSError, match="denied"):
        enforcement.apply_linux(plugin_root=tmp_path)


def test_darwin_launch_embeds_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(enforcement.shutil, "which", lambda name: "/usr/bin/sandbox-exec")
    root = tmp_path / "plugin"
    command = enforcement.darwin_launch(["host", "demo"], plugin_root=root)
    assert command[:2] == ["/usr/bin/sandbox-exec", "-p"]
    assert command[3:] == ["host", "demo"]
    profile = command[2]
    assert "(deny default)" in profile
    assert "(deny network*)" in profile
    assert '(literal "/")' not in profile
    assert '(subpath "/private/var/db/dyld")' not in profile
    assert '(subpath "/private/etc")' not in profile
    assert '(subpath "/private/etc/ssl")' not in profile
    assert '(subpath "/etc")' not in profile
    # Global read-metadata would let sandboxed code open arbitrary user files.
    assert "(allow file-read-metadata)" not in profile
    assert all(not line.strip().startswith("#") for line in profile.splitlines())
    assert f"(subpath {enforcement._quote(root)})" in profile


def test_darwin_launch_requires_seatbelt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(enforcement.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="E_UNSUPPORTED_ENV"):
        enforcement.darwin_launch(["host"], plugin_root=tmp_path)


def test_native_helper_refuses_to_compile_inside_source_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """编译目录绝不允许落在源码树里。

    实测事故（2026-11-24）：临时根不可写时，``mkdtemp`` 会静默回退到 ``cwd``。
    从源码树启动的插件宿主因此把 shim 编译进了 ``src/omnicrawler/plugins/`` 里，
    累积出 65 个空目录 —— 它们被 .gitignore 覆盖，``git status`` 一个都看不见，
    而 mypy 扫 ``src/`` 时会 ``PermissionError`` 直接崩。

    2026-11-26 修正（ubuntu CI 判红后）：本用例原来用**不存在的**路径冒充 ``mkdtemp`` 的
    返回值。``_probe_writable`` 加进来以后（它要先往新目录里写一个探测文件），
    探测文件写不进去，失败原因就变成了「不可写」，源码树判定**根本没被走到** ——
    断言仍在等「inside the source tree」，于是这条守卫在 Linux 上恒定变红。
    现在改用一棵**真实存在**的假源码树：探测文件写得进去，判定才真正落在
    「是否在源码树里」这一条上。

    同时去掉 Linux 限制：判据与被测平台无关，留在 Windows 上跳过，等于让开发机
    （Windows）永远看不见它 —— 这次分叉正是这样攒下来的。
    """
    fake_package = tmp_path / "src" / "omnicrawler" / "plugins"
    fake_package.mkdir(parents=True)
    leaked = fake_package / "omnicrawler-landlock-selftest"
    leaked.mkdir()
    monkeypatch.setattr(enforcement, "_PACKAGE_DIR", fake_package)
    monkeypatch.setattr(enforcement, "_candidate_roots", lambda: (tmp_path,))
    monkeypatch.setattr(enforcement.tempfile, "mkdtemp", lambda **kwargs: str(leaked))
    monkeypatch.setattr(enforcement, "_native_module", None, raising=False)
    monkeypatch.delenv("OMNICRAWL_LANDLOCK_HELPER", raising=False)
    removed: list[Path] = []
    monkeypatch.setattr(
        enforcement.shutil,
        "rmtree",
        lambda path, **kwargs: removed.append(Path(path)),
    )

    with pytest.raises(RuntimeError, match="inside the source tree"):
        enforcement._native_helper()
    assert removed == [leaked], "拒绝之后必须把已建出的目录删掉，不能只报错"


def test_native_helper_wipes_build_dir_when_compilation_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """编译失败不许留下孤儿目录 —— 这正是 65 个空目录的成因。"""
    build_dir = tmp_path / "omnicrawler-landlock-build"
    build_dir.mkdir()
    monkeypatch.setattr(enforcement, "_helper_build_dir", lambda: build_dir)
    monkeypatch.setattr(enforcement, "_native_module", None, raising=False)
    monkeypatch.delenv("OMNICRAWL_LANDLOCK_HELPER", raising=False)
    monkeypatch.setattr(
        enforcement.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 1, "", "compiler unavailable"),
    )

    with pytest.raises(RuntimeError, match="native Landlock shim compilation failed"):
        enforcement._native_helper()
    assert not build_dir.exists(), "编译失败后构建目录必须被清掉"


def test_landlock_abi_below_4_refuses_to_load() -> None:
    """Landlock network rules need ABI >= 4; older kernels must fail closed."""
    import ctypes

    class _Libc:
        @staticmethod
        def syscall(*args: object) -> int:
            return 3  # ABI 3 — no network handled support

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: _Libc())
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(OSError, match="ABI >= 4"):
        enforcement._landlock(0x1FFF, [], [])
    monkeypatch.undo()


@pytest.mark.skipif(sys.platform != "linux", reason="requires the real Linux kernel")
def test_linux_enforcement_allows_imports_and_blocks_escape(tmp_path: Path) -> None:
    """Run in a child: the filter is intentionally irreversible."""
    import json
    import subprocess

    plugin = tmp_path / "probe.py"
    plugin.write_text("def handle(operation, payload):\n    return {'ok': True}\n", encoding="utf-8")
    probe = r"""
import json, os, socket, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2])))
sys.path.insert(0, str(Path(sys.argv[1])))
from plugin_unix_enforcement import apply_linux
from pathlib import Path
apply_linux(plugin_root=Path(sys.argv[1]))
import probe
result = {}
try:
    s = socket.socket()
    s.settimeout(2)
    s.connect(('127.0.0.1', 1))
    s.close()
    result['network'] = 'allowed'
except OSError:
    result['network'] = 'denied'
try:
    Path('/etc/passwd').read_text()
    result['file'] = 'allowed'
except OSError:
    result['file'] = 'denied'
result['import'] = probe.handle('', {})['ok']
print(json.dumps(result))
"""
    source = Path(enforcement.__file__).resolve().parent
    completed = subprocess.run(
        [sys.executable, "-I", "-S", "-c", probe, str(tmp_path), str(source)],
        capture_output=True, text=True, timeout=15,
        env={key: value for key, value in {**os.environ, "PYTHONPATH": str(source)}.items()
             if key != "PYTHONHOME"}, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == {"network": "denied", "file": "denied", "import": True}


@pytest.mark.skipif(sys.platform != "darwin", reason="requires real macOS Seatbelt")
def test_seatbelt_allows_plugin_read_and_blocks_escape(tmp_path: Path) -> None:
    import json
    import subprocess

    plugin = tmp_path / "probe.py"
    plugin.write_text("value = 42\n", encoding="utf-8")
    probe = "import json,socket,sys; sys.path.insert(0,sys.argv[1]); import probe; result={'import': probe.value}\n"
    probe += "\n".join((
        "try: s=socket.socket(); s.settimeout(2); s.connect(('127.0.0.1',1)); s.close(); result['network']='allowed'",
        "except OSError: result['network']='denied'",
        "try: open('/private/etc/passwd').read(); result['file']='allowed'",
        "except OSError: result['file']='denied'",
        "print(json.dumps(result))",
    ))
    command = enforcement.darwin_launch(
        [sys.executable, "-S", "-c", probe, str(tmp_path)], plugin_root=tmp_path
    )
    completed = subprocess.run(command, capture_output=True, text=True, timeout=15, check=False)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == {"import": 42, "network": "denied", "file": "denied"}
