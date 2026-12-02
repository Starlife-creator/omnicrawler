"""从 `CHANGELOG.md` 生成固定格式的「本版改了什么」块（中英双语）。

用法::

    python tools/releasing/release_notes.py --version 1.2.5 --out /tmp/whats-changed.md
    python tools/releasing/release_notes.py --version 1.2.5 --out x.md --require-english

`--require-english` 为发布路径专用：缺 `### English` 直接非零退出。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.releasing.release_notes import (  # noqa: E402
    missing_english,
    parse_version_section,
    render_whats_changed,
)

CHANGELOG = "CHANGELOG.md"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the bilingual what-changed block")
    parser.add_argument("--version", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--project-root", type=Path, default=_ROOT)
    parser.add_argument(
        "--require-english",
        action="store_true",
        help="发布路径专用：缺英文段即失败",
    )
    args = parser.parse_args(argv)

    changelog = args.project_root / CHANGELOG
    if not changelog.is_file():
        print(f"找不到 {changelog}", file=sys.stderr)
        return 2
    section = parse_version_section(changelog.read_text(encoding="utf-8"), args.version)
    if section is None:
        print(f"{CHANGELOG} 里没有版本 {args.version} 的段", file=sys.stderr)
        return 2
    if not section.has_any_change():
        print(f"{args.version} 段里一条变更都没解析到 —— 发布说明不得为空", file=sys.stderr)
        return 2
    if args.require_english and missing_english(section):
        print(
            f"{args.version} 段缺 `### English`（或它是空的）。"
            "发布说明要有一份简短英文版；请在 CHANGELOG.md 里加 `### English` 段（人写，不机翻）。",
            file=sys.stderr,
        )
        return 1

    block = render_whats_changed(section)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(block, encoding="utf-8")
    print(f"已生成 {args.out}（{len(block)} 字符）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
