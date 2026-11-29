"""mypy 门禁的包装器：缓存目录不可写时自动换到临时目录。

## 这个包装器解决什么

``python -m mypy src/omnicrawler`` 默认把缓存落在 ``.mypy_cache/<pyver>/``。
那个目录在几种**完全正常**的环境里是不可写的：

- 受限沙箱 / AppContainer 里的构建代理；
- 只读挂载的 CI 工作区（有些企业流水线如此）；
- 目录的 ACL 被别的工具（防病毒、包管理器的临时限制）改过。

此时 mypy **不是**报「缓存不可写」，而是：

```
error: INTERNAL ERROR -- Please try using mypy master on GitHub:
...
sqlite3.OperationalError: unable to open database file
```

（2026-11-29 实测复现：对 `.mypy_cache/3.13` 下任意新文件 `write_text` 抛
``PermissionError`，而 mypy 报的是上面那段看不出根因的 INTERNAL ERROR。）

后果是**误诊**：看报告的人会以为 mypy 本身坏了 / 代码有严重问题，
而真相只是「缓存目录写不进去」。判据被环境问题污染，比没有门禁更误导。

## 做法

1. 探一次默认缓存目录是否可写（真的写一个探针文件再删掉，不信 `os.access`）；
2. 不可写 ⇒ 换成 `tempfile.mkdtemp()` 并**在输出里显式说明**；
3. 运行 mypy 并透传退出码与输出。

## 为什么探写法是「真的写」

``os.access`` 在这类场景会误报 True（只查 ACL 的允许位，不看完整性标签 /
AppContainer 授权）。本项目已有同源教训：``requires_writable_data_dir``
必须真打开一次 `.registry.lock` 才算数。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _cache_dir_is_writable(cache_dir: Path) -> bool:
    """真的写一个探针文件；不信 os.access（它看不到完整性标签与 AppContainer 授权）。"""
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        probe = cache_dir / ".writable-probe"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _enable_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _enable_utf8()
    parser = argparse.ArgumentParser(description="跑 mypy；缓存目录不可写时自动降级到临时目录")
    parser.add_argument("targets", nargs="*", default=["src/omnicrawler"])
    parser.add_argument("--cache-dir", default=str(_ROOT / ".mypy_cache"))
    parser.add_argument("--extra", nargs=argparse.REMAINDER, default=[])
    args = parser.parse_args(argv)

    cache_dir = Path(args.cache_dir)
    fallback_dir: str | None = None

    if _cache_dir_is_writable(cache_dir):
        effective_cache: str | None = None  # 用 mypy 自己的默认口径
    else:
        fallback_dir = tempfile.mkdtemp(prefix="omnicrawler-mypy-cache-")
        effective_cache = fallback_dir
        print(
            f"[note] 缓存目录不可写（{cache_dir}）——本次改用临时目录 {fallback_dir}。"
            " 代码判据不受影响；只是这批结果不会跨次复用。",
            file=sys.stderr,
        )

    command = [sys.executable, "-m", "mypy"]
    if effective_cache:
        command += ["--cache-dir", effective_cache]
    command += list(args.targets) + list(args.extra)

    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    done = subprocess.run(command, cwd=_ROOT, env=env)
    return done.returncode


if __name__ == "__main__":
    sys.exit(main())
