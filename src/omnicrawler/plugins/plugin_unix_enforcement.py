"""Standard-library-only Unix confinement for the plugin host.

``apply_linux`` is a one-way, in-process operation and must be called *before*
loading a plugin. Landlock ABI 4+ confines file access and network bind/connect.
The native ABI helper is compiled in the parent before child confinement.

``darwin_launch`` wraps the already-resolved sandbox-host command with
``sandbox-exec``. This module deliberately has no dependency on the host
package, so its Linux entry point remains usable in the frozen host.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# ★ 2026-12-03：与 `plugin_os_sandbox.E_UNSUPPORTED_ENV` 必须**相等**，但不能用相对 import。
#   同 `plugin_subprocess` 那条：本模块会被当**脚本**跑（测试里 `python -I -S -c` 直接导入它），
#   相对 import 会报 `attempted relative import with no known parent package`。
#   两份字面量由 `test_protocol_error_codes_agree.py` 守住相等。
E_UNSUPPORTED_ENV = "E_UNSUPPORTED_ENV"

_PR_SET_NO_NEW_PRIVS = 38
_PR_SET_SECCOMP = 22
_SECCOMP_SET_MODE_FILTER = 1
_RET_KILL = 0x80000000
_RET_ERRNO = 0x00050001
_RET_ALLOW = 0x7FFF0000
# Landlock did not add socket bind/connect rules until ABI 4.
LANDLOCK_NETWORK_MIN_ABI = 4
# ABI v1 includes the full file/access set through REFER (bit 13).
_LANDLOCK_ACCESS_V1 = (1 << 13) - 1
_BPF_LD = 0
_BPF_JMP = 0x05
_BPF_JEQ = 0x10
_BPF_JSET = 0x40
_BPF_K = 0x00  # immediate constant in BPF_LD/JMP/RET, not the RET register class
_BPF_RET = 6


def _utf8_env() -> dict[str, str]:
    """Child environment forced to UTF-8; this module must stay standalone.

    The shim compiler is an external program (cc), so its stderr is decoded
    the same way everywhere instead of following the Windows console code page.
    """
    return {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}


def _syscall_number(name: str) -> int:
    machine = os.uname().machine
    if machine not in ("x86_64", "aarch64"):
        raise RuntimeError(f"{E_UNSUPPORTED_ENV}: unsupported seccomp architecture {machine}")
    numbers = {
        "socket": (41, 198), "socketpair": (53, 199), "ptrace": (101, 117),
        "bpf": (321, 280), "process_vm_readv": (310, 270),
        "process_vm_writev": (311, 271), "kexec_load": (246, 104),
    }
    return numbers[name][0 if machine == "x86_64" else 1]


def _landlock_abi(libc: Any) -> int:
    """Query ABI using the kernel's NULL/zero/1 version-query contract."""
    import ctypes

    ctypes.set_errno(0)
    return libc.syscall(444, ctypes.c_void_p(), ctypes.c_size_t(0), ctypes.c_uint(1))


def linux_capability() -> bool:
    """Check the network-capable Landlock ABI and seccomp without enforcing them."""
    import ctypes

    if sys.platform != "linux" or os.uname().machine not in ("x86_64", "aarch64"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        abi = _landlock_abi(libc)
        if abi < LANDLOCK_NETWORK_MIN_ABI:
            return False
        # This changes no process state; PR_GET_SECCOMP only reads the mode.
        return _prctl(libc, 21, 0) >= 0
    except (OSError, AttributeError, TypeError):
        return False


def _prctl(libc: Any, option: int, arg2: Any = 0, arg3: Any = 0) -> int:
    import ctypes

    number = 157 if os.uname().machine == "x86_64" else 167

    def argument(value: Any) -> Any:
        return ctypes.c_ulong(value) if isinstance(value, int) else value

    return libc.syscall(number, option, argument(arg2), argument(arg3), 0, 0)


def _sock_filter() -> Any:
    """Kill unknown ABIs and deny network/cross-process/kernel attack surfaces."""
    import ctypes
    import struct

    class Filter(ctypes.Structure):
        _fields_ = [
            ("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte),
            ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint32),
        ]

    class Program(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(Filter))]

    machine = os.uname().machine
    audit = 0xC000003E if machine == "x86_64" else 0xC00000B7
    if sys.platform != "linux" or machine not in ("x86_64", "aarch64"):
        raise RuntimeError(f"{E_UNSUPPORTED_ENV}: seccomp requires a supported Linux architecture")
    # seccomp_data.nr and arch are fixed by the kernel ABI on both supported CPUs.
    instructions = [
        (_BPF_LD | 0x20 | _BPF_K, 0, 0, 4),
        (_BPF_JMP | _BPF_JEQ | _BPF_K, 1, 0, audit),
        (_BPF_RET | _BPF_K, 0, 0, _RET_KILL),
        (_BPF_LD | 0x20 | _BPF_K, 0, 0, 0),
        # x32 syscall numbers have this bit; never confuse them with native ABI.
        (_BPF_JMP | _BPF_JSET | _BPF_K, 0, 1, 0x40000000),
        (_BPF_RET | _BPF_K, 0, 0, _RET_KILL),
    ]
    names = (
        "socket", "socketpair", "ptrace", "bpf", "process_vm_readv",
        "process_vm_writev", "kexec_load",
    )
    instructions.extend(
        (_BPF_JMP | _BPF_JEQ | _BPF_K, 0, 1, _syscall_number(name))
        for name in names
    )
    instructions.extend([
        (_BPF_RET | _BPF_K, 0, 0, _RET_ALLOW),
        (_BPF_RET | _BPF_K, 0, 0, _RET_ERRNO),
        (_BPF_RET | _BPF_K, 0, 0, _RET_ERRNO),
    ])
    if struct.calcsize("P") != 8:
        raise RuntimeError(f"{E_UNSUPPORTED_ENV}: seccomp requires a 64-bit interpreter")
    array = (Filter * len(instructions))(
        *(Filter(code, jt, jf, k) for code, jt, jf, k in instructions)
    )
    return bytes(array)


_NATIVE_LANDLOCK_SOURCE = r'''
#define _GNU_SOURCE
#include <signal.h>
#include <Python.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <linux/seccomp.h>
#include <linux/filter.h>
#include <asm/unistd.h>
#include <linux/audit.h>
#include <stddef.h>
#include <unistd.h>
struct attr { uint64_t handled_access_fs, handled_access_net, scoped; };
struct beneath { uint64_t allowed_access; int32_t parent_fd; };
static int add_rule(int ruleset, uint64_t access, const char *text) {
  int fd = open(text, O_PATH | O_CLOEXEC);
  if (fd < 0) return -1;
  struct beneath rule = {access, fd};
  int result = (int)syscall(SYS_landlock_add_rule, ruleset, 1, &rule, 0);
  int saved = errno; close(fd); errno = saved;
  return result;
}
static PyObject *install(PyObject *self, PyObject *args) {
  unsigned long long handled; PyObject *read_paths, *write_paths;
  if (!PyArg_ParseTuple(args, "KOO", &handled, &read_paths, &write_paths)) return NULL;
  struct attr attr = {(uint64_t)handled, (1ULL << 2) - 1, 0};
  int ruleset = (int)syscall(SYS_landlock_create_ruleset, &attr, 16, 0);
  if (ruleset < 0 && errno == EINVAL) ruleset = (int)syscall(SYS_landlock_create_ruleset, &attr, 16, 0);
  if (ruleset < 0 && errno == EINVAL) ruleset = (int)syscall(SYS_landlock_create_ruleset, &attr, 8, 0);
  if (ruleset < 0) return PyErr_SetFromErrno(PyExc_OSError);
  /* Read-only subset of the handled file-access bits. ABI v1 order is
   * execute, write_file, read_file, read_dir, remove_dir, remove_file,
   * make_char, make_dir, make_reg, make_sock, make_fifo, make_block,
   * make_sym, refer. Keep only execute/read_file/read_dir/refer for read
   * roots; write-capable paths are granted below with the full handled mask. */
  uint64_t read_access = handled & ((1ULL << 0) | (1ULL << 2) | (1ULL << 3) | (1ULL << 13));
  Py_ssize_t count = PySequence_Size(read_paths);
  for (Py_ssize_t i = 0; i < count; ++i) {
    PyObject *path = PySequence_GetItem(read_paths, i);
    const char *text = PyUnicode_AsUTF8(path);
    if (!text) { Py_XDECREF(path); close(ruleset); return NULL; }
    if (add_rule(ruleset, read_access, text) < 0) { Py_DECREF(path); close(ruleset); return PyErr_SetFromErrno(PyExc_OSError); }
    Py_DECREF(path);
  }
  count = PySequence_Size(write_paths);
  for (Py_ssize_t i = 0; i < count; ++i) {
    PyObject *path = PySequence_GetItem(write_paths, i);
    const char *text = PyUnicode_AsUTF8(path);
    if (!text) { Py_XDECREF(path); close(ruleset); return NULL; }
    if (add_rule(ruleset, (uint64_t)handled, text) < 0) { Py_DECREF(path); close(ruleset); return PyErr_SetFromErrno(PyExc_OSError); }
    Py_DECREF(path);
  }
  if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) || syscall(SYS_landlock_restrict_self, ruleset, 0)) {
    int saved = errno; close(ruleset); errno = saved; return PyErr_SetFromErrno(PyExc_OSError);
  }
  close(ruleset); Py_RETURN_NONE;
}
static PyObject *seccomp_install(PyObject *self, PyObject *args) {
  Py_buffer view;
  if (!PyArg_ParseTuple(args, "y*", &view)) return NULL;
  if (view.len % (Py_ssize_t)sizeof(struct sock_filter) != 0) {
    PyBuffer_Release(&view); return PyErr_Format(PyExc_ValueError, "invalid BPF program length");
  }
  struct sock_fprog program = {(unsigned short)(view.len / sizeof(struct sock_filter)), (struct sock_filter *)view.buf};
  int result = (int)syscall(__NR_seccomp, SECCOMP_SET_MODE_FILTER, 0UL, &program);
  PyBuffer_Release(&view);
  if (result < 0) return PyErr_SetFromErrno(PyExc_OSError);
  Py_RETURN_NONE;
}
static PyMethodDef methods[] = {{"install", install, METH_VARARGS}, {"seccomp_install", seccomp_install, METH_VARARGS}, {NULL, NULL, 0, NULL}};
static struct PyModuleDef module = {PyModuleDef_HEAD_INIT, "omnicrawler_landlock", NULL, -1, methods};
PyMODINIT_FUNC PyInit_omnicrawler_landlock(void) { return PyModule_Create(&module); }
'''


_PACKAGE_DIR = Path(__file__).resolve().parent


def _candidate_roots() -> tuple[Path, ...]:
    """Writable temp roots to try, most preferred first.

    ``tempfile.gettempdir()`` alone is not enough: when no temp root is writable, the
    stdlib silently falls back to ``cwd``. A plugin host started from the source tree
    then compiled inside ``src/omnicrawler/plugins/``, which is how 65 empty
    ``omnicrawler-landlock-*`` directories accumulated — invisible to ``git status``
    because they were git-ignored.

    Candidates are ordered so an explicitly configured root wins, and the fallback
    is never the process working directory.
    """
    roots: list[Path] = []
    for name in ("OMNICRAWL_TEMP_ROOT", "TMPDIR", "TEMP", "TMP"):
        value = os.environ.get(name)
        if value:
            roots.append(Path(value))
    roots.append(Path(tempfile.gettempdir()))
    unique: list[Path] = []
    for root in roots:
        try:
            resolved = root.expanduser().resolve()
        except OSError:
            continue
        if resolved not in unique:
            unique.append(resolved)
    return tuple(unique)


def _is_inside_source_tree(directory: Path) -> bool:
    """True when ``directory`` is the plugin package or below it."""
    return directory == _PACKAGE_DIR or _PACKAGE_DIR in directory.parents


def _probe_writable(root: Path) -> Path | None:
    """Create a directory under ``root`` and write in it; ``None`` when unusable.

    Writing a file inside the new directory is what separates "the root exists"
    from "this process may write here": a root can accept the directory through an
    inherited ACE that then denies file creation (observed on a locked-down
    Windows temp profile).
    """
    try:
        created = Path(tempfile.mkdtemp(prefix="omnicrawler-landlock-", dir=root))
    except OSError:
        return None
    try:
        probe = created / ".write-probe"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
    except OSError:
        shutil.rmtree(created, ignore_errors=True)
        return None
    return created


def _helper_build_dir() -> Path:
    """Return a writable build directory that is never inside the source tree.

    The previous version called a bare ``mkdtemp()`` and trusted it. A sandbox whose
    temp root is unwritable makes that call fall back to ``cwd`` **without raising**,
    so "it worked" was never evidence that it worked outside the repository.
    """
    rejected: list[str] = []
    for root in _candidate_roots():
        created = _probe_writable(root)
        if created is None:
            rejected.append(f"{root}: not writable")
            continue
        if _is_inside_source_tree(created):
            shutil.rmtree(created, ignore_errors=True)
            rejected.append(f"{root}: resolves inside the source tree")
            continue
        return created
    raise RuntimeError(
        f"{E_UNSUPPORTED_ENV}: the native Landlock shim needs a writable temp "
        f"directory outside the source tree, and none is available "
        f"({chr(59).join(rejected)}); set OMNICRAWL_TEMP_ROOT (or TEMP/TMPDIR) "
        f"to a writable directory, or set OMNICRAWL_LANDLOCK_HELPER to a prebuilt shim"
    )


def _native_helper():
    """Build once before irreversible file confinement; ctypes is not ABI-safe here.

    The compiled shim outlives this call (the module is cached for the process),
    so its build directory is kept only for the duration of the build and wiped
    on every failure. Leaving it behind was the leak: a failed compile left an
    ownerless directory wherever the process happened to be running.
    """
    cached = globals().get("_native_module")
    if cached is not None:
        return cached
    import sysconfig

    # Bound on every path: the prebuilt-shim branch never creates a build directory,
    # so leaving this unbound made the success path raise UnboundLocalError.
    build_directory: Path | None = None
    supplied = os.environ.get("OMNICRAWL_LANDLOCK_HELPER")
    if supplied:
        extension = Path(supplied)
        if not extension.is_file():
            raise RuntimeError(f"{E_UNSUPPORTED_ENV}: prebuilt native Landlock shim is unavailable")
    else:
        build_directory = _helper_build_dir()
        try:
            source = build_directory / "landlock.c"
            extension = build_directory / "omnicrawler_landlock.so"
            source.write_text(_NATIVE_LANDLOCK_SOURCE, encoding="utf-8")
            includes = sysconfig.get_paths()["include"]
            command = [
                os.environ.get("CC", "cc"),
                "-shared",
                "-fPIC",
                str(source),
                "-I",
                includes,
                "-o",
                str(extension),
            ]
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_utf8_env(),
                check=False,
            )
            if result.returncode:
                raise RuntimeError(
                    f"{E_UNSUPPORTED_ENV}: native Landlock shim compilation failed: "
                    f"{result.stderr[-500:]}"
                )
        except BaseException:
            # No shim means no reason to keep the scratch directory behind;
            # every failure path used to leave exactly such an orphan.
            shutil.rmtree(build_directory, ignore_errors=True)
            raise
    import importlib.util
    spec = importlib.util.spec_from_file_location("omnicrawler_landlock", extension)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"{E_UNSUPPORTED_ENV}: native Landlock shim cannot load")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if build_directory is not None:
        # The mapping stays valid after the file is unlinked, so the shim is
        # released when the process that needed it exits.
        import atexit

        atexit.register(shutil.rmtree, build_directory, ignore_errors=True)
    globals()["_native_module"] = module
    return module


def _native_landlock(
    handled: int, read_paths: Sequence[Path], write_paths: Sequence[Path]
) -> None:
    _native_helper().install(
        handled,
        tuple(str(path) for path in read_paths),
        tuple(str(path) for path in write_paths),
    )


def _landlock(access_fs: int, read_paths: Sequence[Path], write_paths: Sequence[Path]) -> None:
    import ctypes

    if sys.platform != "linux":
        raise OSError(22, "Landlock is unavailable on this platform")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long

    abi = _landlock_abi(libc)
    if abi < LANDLOCK_NETWORK_MIN_ABI:
        raise OSError(
            22,
            f"Landlock network rules require ABI >= {LANDLOCK_NETWORK_MIN_ABI}; "
            "refusing to load without socket confinement",
        )
    handled = access_fs & _LANDLOCK_ACCESS_V1
    handled &= (1 << 13) - 1

    _native_landlock(handled, read_paths, write_paths)


_RUNTIME_ROOTS_ENV = "OMNICRAWL_PLUGIN_RUNTIME_ROOTS"
_RUNTIME_READ_ROOTS_ENV = "OMNICRAWL_PLUGIN_RUNTIME_READ_ROOTS"

#: ★ 2026-12-05：插件声明依赖的**只读导入根**（与子进程 ``sys.path`` 同源）。
#:
#: 为什么必须在这里读它：``plugin_sandbox`` 把它写进 child env 是为了让子进程
#: ``import`` 得到声明的依赖；但在 Linux/macOS 上，Landlock/Seatbelt 会**先**
#: 拒绝一切未授权的读 —— 于是「sys.path 里有、文件系统读不到」＝ 插件在
#: ``import`` 期拿到 ``PermissionError``，而错误信息指向沙箱而不是缺失的依赖。
#:
#: ★ 只读：它只进 read 集合，**永不**进 ``_RUNTIME_ROOTS_ENV``（可写根）。
#:   逃逸校验（``Path.resolve()`` + ``is_relative_to``）已在宿主侧
#:   ``plugin_dep_roots`` 完成，这里只做「是目录」的兜底复核。
_DEP_ROOTS_ENV = "OMNICRAWL_PLUGIN_DEP_ROOTS"


def _standard_library_roots() -> tuple[Path, ...]:
    """Resolve interpreter/standard-library roots without trusting every sysconfig dir.

    On hosted CI Python, ``sysconfig.get_paths()`` can collapse to broad
    prefixes such as ``/usr``; granting those recursively defeats the sandbox.
    ``sys.path`` in the isolated ``python -I -S`` host is already the minimal
    runtime import set (stdlib, platlib, script dir), which is what the plugin
    interpreter actually needs to read.
    """
    roots = {Path(path).resolve() for path in sys.path if path and Path(path).is_dir()}
    roots.update(
        Path(value).resolve()
        for value in (sys.prefix, sys.base_prefix)
        if value and Path(value).is_dir()
    )
    return tuple(sorted(roots, key=str))


def _dep_roots(environment: Mapping[str, str]) -> tuple[Path, ...]:
    """插件声明依赖的只读导入根（★ 2026-12-05）。

    与 :func:`_runtime_roots` 的 read 集合**合并使用**，不替代它：
    ``_RUNTIME_READ_ROOTS_ENV`` 是解释器/标准库根，由宿主按 ``_standard_library_roots()``
    填入；本键是插件自己声明的第三方依赖根。两者都是只读。

    ★ 逃逸校验（``Path.resolve()`` + ``is_relative_to``）已在宿主侧
    ``plugin_dep_roots`` 完成；这里只复核「是目录」，不重复实现判据 ——
    两份逃逸判据会漂移。
    """
    return tuple(
        Path(value).resolve()
        for value in environment.get(_DEP_ROOTS_ENV, "").split(os.pathsep)
        if value and Path(value).is_dir()
    )


def _runtime_roots(environment: Mapping[str, str]) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    read = tuple(
        Path(value).resolve()
        for value in environment.get(_RUNTIME_READ_ROOTS_ENV, "").split(os.pathsep)
        if value and Path(value).is_dir()
    )
    write = tuple(
        Path(value).resolve()
        for value in environment.get(_RUNTIME_ROOTS_ENV, "").split(os.pathsep)
        if value and Path(value).is_dir()
    )
    return read, write


def _runtime_scope(environment: Mapping[str, str]) -> dict[str, object]:
    """Confinement operations that touch only the declared plugin temp scope."""
    return {
        "runtime_roots": _runtime_roots(environment)[1],
    }


def _linux_runtime_roots() -> tuple[Path, ...]:
    return tuple(
        Path(value) for value in (
            "/lib", "/lib64", "/usr/lib", "/usr/local/lib",
            "/etc/ssl", "/usr/share/zoneinfo",
        ) if Path(value).exists()
    )


def apply_linux(*, plugin_root: Path, verified_entry_dir: Path | None = None) -> str:
    """Install irreversible file and socket confinement before plugin import.

    A failure is fail-closed: the caller must not load plugin code. Read-only
    access is limited to interpreter/standard-library roots, the verified
    entry, and the plugin itself. Only the broker's dedicated temporary scope
    is writable; unrelated process temporary directories are never authorized.
    """
    if sys.platform != "linux":
        raise RuntimeError(f"{E_UNSUPPORTED_ENV}: Landlock requires Linux")
    runtime_read, runtime_write = _runtime_roots(os.environ)
    roots = (*_standard_library_roots(), *_linux_runtime_roots(), plugin_root.resolve())
    roots = tuple(root for root in roots if root not in runtime_write)
    roots += tuple(root for root in runtime_read if root not in runtime_write)
    # ★ 2026-12-05：插件声明依赖的只读导入根。
    #   不加这一段，Landlock 会拒绝插件读它自己的依赖 —— 表现为 import 期
    #   ``PermissionError``，而错误信息指向沙箱而不是「依赖没给到」。
    #   ★ 只读：永不进 ``runtime_write``。
    roots += tuple(root for root in _dep_roots(os.environ) if root not in runtime_write)
    supplied_helper = os.environ.get("OMNICRAWL_LANDLOCK_HELPER")
    if supplied_helper:
        roots += (Path(supplied_helper).resolve().parent,)
    if verified_entry_dir is not None:
        roots += (verified_entry_dir.resolve(),)
    _landlock(_LANDLOCK_ACCESS_V1, roots, runtime_write)
    return "landlock"


def _quote(path: Path) -> str:
    return '"' + str(path.resolve()).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _macos_runtime_roots() -> tuple[Path, ...]:
    executable = Path(sys.executable).resolve()
    roots = [executable, executable.parent, sys.base_prefix and Path(sys.base_prefix).resolve()]
    for parent in executable.parents:
        if parent.name in ("Python", "hostedtoolcache"):
            roots.append(parent)
            if parent.name == "Python":
                roots.append(parent.parent)
    return tuple(path for path in roots if path)


def darwin_profile(*, plugin_root: Path, verified_entry_dir: Path | None = None) -> str:
    """Return a fail-closed Seatbelt profile with no direct network access."""
    roots = (*_standard_library_roots(), *_macos_runtime_roots(), plugin_root.resolve())
    if verified_entry_dir is not None:
        roots += (verified_entry_dir.resolve(),)
    runtime_read, runtime_write = _runtime_roots(os.environ)
    roots += runtime_read
    # ★ 2026-12-05：同 apply_linux —— 依赖根必须进 Seatbelt 的读授权，
    #   否则插件 import 自己声明的依赖会被 deny default 挡下。
    roots += _dep_roots(os.environ)
    writable_roots = runtime_write
    writable = "\n".join(f"  (subpath {_quote(root)})" for root in writable_roots)
    roots = tuple(root for root in roots if root not in writable_roots)
    allow = "\n".join(f"  (subpath {_quote(root)})" for root in roots)
    executable = Path(sys.executable).resolve()
    runtime_paths = (executable, *executable.parents[:4])
    runtime = "\n".join(
        f"  (subpath {_quote(path)})"
        for path in runtime_paths
        if path != Path(path.anchor)
    )
    return f"""(version 1)
(deny default)
(allow signal (target self))
(allow process-exec process-fork)
(allow mach-lookup)
(allow sysctl-read)
(allow system-info)
(allow iokit-open)
(allow file-read* file-write* (subpath "/dev"))
(allow file-read*
{allow}
)
(allow process-exec
{runtime}
  (literal "/usr/bin/sandbox-exec"))
(allow file-read*
  (subpath "/usr/bin")
  (subpath "/bin")
  (subpath "/System/Library")
  (subpath "/Library/Apple")
  (subpath "/Library/Frameworks/Python.framework")
  (subpath "/Library/Frameworks")
  (subpath "/opt/hostedtoolcache")
  (subpath "/Library/Developer")
  (subpath "/System/Volumes/Preboot")
  (subpath "/usr/local/share")
  (subpath "/usr/share")
  (subpath "/dev")
  (literal "/private/etc/resolv.conf")
  (literal "/private/etc/hosts"))
(allow file-write* (literal "/dev/null"))
(allow file-read* file-write*
{writable}
)
(deny file-read*
  (literal "/private/etc/passwd")
)
(deny network*)
"""


def darwin_launch(
    command: Sequence[str], *, plugin_root: Path, verified_entry_dir: Path | None = None
) -> list[str]:
    """Return a ``sandbox-exec`` command with the profile embedded inline."""
    executable = shutil.which("sandbox-exec")
    if executable is None:
        raise RuntimeError(f"{E_UNSUPPORTED_ENV}: sandbox-exec unavailable")
    profile = darwin_profile(plugin_root=plugin_root, verified_entry_dir=verified_entry_dir)
    return [executable, "-p", profile, *command]
