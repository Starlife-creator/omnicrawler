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

#: 与 `tools/gate_registry.SKIP_EXIT_CODE` 同一个约定：门禁自述「环境缺能力」。
#: 这里不 import 那个模块，避免包装器依赖门禁清单（它要能独立运行）。
SKIP_EXIT_CODE = 77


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
    effective_cache: str | None = None

    if not _cache_dir_is_writable(cache_dir):
        # ★ 2026-11-30 修：原先直接 mkdtemp 当兜底，**从不验证兜底本身可写**。
        # 在「进程整体处于低完整性令牌」的环境里（沙箱 / AppContainer），
        # 新建目录的 DACL 不含该包 SID ⇒ 兜底目录同样写不进去，mypy 仍然抛
        # ``sqlite3.OperationalError: unable to open database file`` 的
        # INTERNAL ERROR。于是包装器「看起来处理了」，实际上把同一个误导性
        # 报错原样转给了读报告的人 —— 比不包装更糟，因为它还多了一句
        # 「已改用临时目录」的假承诺。
        fallback = tempfile.mkdtemp(prefix="omnicrawler-mypy-cache-")
        if _cache_dir_is_writable(Path(fallback)):
            effective_cache = fallback
            print(
                f"[note] 缓存目录不可写（{cache_dir}）——本次改用临时目录 {fallback}。"
                " 代码判据不受影响；只是这批结果不会跨次复用。",
                file=sys.stderr,
            )
        else:
            # 两个位置都写不进去 ⇒ 这是**环境缺能力**，不是代码问题。
            # 按本仓既有的「门禁自述跳过」约定（SKIP_EXIT_CODE=77，末行写原因）
            # 退出：让汇总把它记为「跳过」并带上可读原因，而不是伪装成一次
            # mypy 失败（那会训练人忽略红色）。
            reason = (
                f"[skip] mypy 无法运行：默认缓存目录（{cache_dir}）与临时兜底目录"
                f"（{fallback}）都不可写。这是执行环境限制（受限沙箱 / 只读工作区 / "
                "ACL 被改），不是类型错误。请在可写环境下重跑本门禁。"
            )
            print(reason, file=sys.stderr)
            return SKIP_EXIT_CODE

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
