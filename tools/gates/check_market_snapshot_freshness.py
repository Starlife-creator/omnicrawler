#!/usr/bin/env python3
"""市场离线快照与市场仓的一致性检查（**警告型**，不阻断）。

## 为什么需要它

主仓 `market/` 是**冻结快照**（`config_defaults.bundled_catalog_dir`），出包时打进发行版，
用户开箱即可离线浏览/安装市场。市场仓 `../OmniCrawler-market/` 才是 source of truth。

两者靠 `tools/market/sync_snapshot.py` 手工同步。**在那之前没有任何门禁看这件事**：
市场仓加了组件，主仓快照不会自动跟上，出包时内置快照就是旧的 —— 而这一点在用户
离线浏览市场之前完全不可见。

## 为什么是警告而不是判红

（2026-12-04 维护者裁定）

1. CI 里**没有兄弟仓**：`checkout_market.py` 按 `constraints/market-ref.txt` 的钉值检出，
   而盯值本身就在同步时跟升。若判红，「市场仓更新但主仓还没同步」会让主仓 CI 红，
   而那时正确的动作是**去同步**，不是改代码；
2. 快照落后是**发布前**该处理的事，不是每次提交都必须满足的不变式。

所以本门禁：

- 有兄弟仓 ⇒ 跑 `sync_snapshot.py --dry-run` 比对，**有差异打 warning**；
- 无兄弟仓（CI 常态）⇒ 跳过并说明原因，**不算通过也不算失败**。

## 反向对照（为什么它不会变成哑门禁）

「无兄弟仓就跳过」最容易退化成「永远跳过」。所以：

    test_market_snapshot_freshness.py::test_snapshot_drift_is_detected

用临时目录造一个**故意不一致**的市场仓，断言本工具**确实报出差异** —— 跳过路径与
检出路径都被执行到。

用法::

    python tools/gates/check_market_snapshot_freshness.py          # 有兄弟仓就比对
    python tools/gates/check_market_snapshot_freshness.py --json   # 机器可读
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

# ★ AGENTS.md 纪律：`python tools/xxx/yyy.py` 的 sys.path[0] 是**脚本目录**，
#   不是仓库根 ⇒ 直接 `import tools.*` 会 ModuleNotFoundError。
#   必须先把这个脚本的仓库根插进 sys.path。
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.child_env import utf8_env  # noqa: E402

OK_MARK = "[OK]"
WARN_MARK = "[WARN]"
SKIP_MARK = "[SKIP]"

_ROOT = Path(__file__).resolve().parents[2]
_SYNC = _ROOT / "tools" / "market" / "sync_snapshot.py"
_MARKET_REPO = _ROOT.parent / "OmniCrawler-market"


def check(root: Path = _ROOT, market_repo: Path | None = None) -> dict[str, object]:
    """比对主仓快照与市场仓；返回 ``{status, detail, differences}``。

    ``status``：``ok``（一致）/ ``drift``（有差异）/ ``skipped``（无兄弟仓或工具缺失）。
    """
    repo = market_repo if market_repo is not None else (root.parent / "OmniCrawler-market")
    sync = root / "tools" / "market" / "sync_snapshot.py"

    if not sync.is_file():
        return {"status": "skipped", "detail": f"缺少同步工具：{sync}", "differences": []}
    if not repo.is_dir():
        return {
            "status": "skipped",
            "detail": (
                "工作区里没有市场仓兄弟目录（CI 常态）⇒ 跳过。",
                "本地可用 `python tools/market/sync_snapshot.py` 同步快照。"
            ),
            "differences": [],
        }

    completed = subprocess.run(
        [sys.executable, str(sync), "--dry-run"],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=utf8_env(),
        timeout=300,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    # sync_snapshot 的 dry-run 只打印「将更新 N 项，删除 M 项」；非零退出即失败。
    if completed.returncode != 0:
        return {
            "status": "skipped",
            "detail": f"同步工具执行失败（退出码 {completed.returncode}）：{output.strip()[:400]}",
            "differences": [],
        }

    numbers = _parse_counts(output)
    if numbers is None:
        return {
            "status": "skipped",
            "detail": f"无法从同步工具输出里解析差异计数：{output.strip()[:400]}",
            "differences": [],
        }
    updated, deleted = numbers
    if updated == 0 and deleted == 0:
        return {"status": "ok", "detail": "主仓快照与市场仓一致", "differences": []}
    return {
        "status": "drift",
        "detail": (
            f"主仓 market/ 快照落后于市场仓：将更新 {updated} 项、删除 {deleted} 项。"
            " 同步命令：`python tools/market/sync_snapshot.py`"
        ),
        "differences": [f"updated={updated}", f"deleted={deleted}"],
    }


def _parse_counts(output: str) -> tuple[int, int] | None:
    """从 dry-run 输出里取 ``(updated, deleted)``。

    ★ 只认这个工具自己的格式（``将更新 N 项，删除 M 项``）。解析不到就返回 ``None``
      —— 由调用方判 skipped 并**把原始输出带出来**，绝不默认成「0 项 = 一致」
      （那会让门禁在格式变化后静默恒绿）。
    """
    import re

    match = re.search(r"将更新\s*(\d+)\s*项[，,]\s*删除\s*(\d+)\s*项", output)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(_ROOT), help="主仓根（默认本文件所在仓库）")
    parser.add_argument("--market-repo", default="", help="市场仓路径（默认同一父目录下的兄弟目录）")
    parser.add_argument("--json", dest="json_output", action="store_true", help="机器可读输出")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    market = Path(args.market_repo).resolve() if args.market_repo else None
    result = check(root, market)

    if args.json_output:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = str(result["status"])
        mark = {"ok": OK_MARK, "drift": WARN_MARK, "skipped": SKIP_MARK}.get(status, WARN_MARK)
        print(f"{mark} {result['detail']}")

    # ★ 永不返回非 0：本门禁是**警告型**（维护者 2026-12-04 裁定）。
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
