#!/usr/bin/env python3
"""Extract translatable strings from OmniCrawler GUI source files.

Scans ``src/omnicrawler/gui/`` for ``_()`` and ``ngettext()`` calls,
outputs a gettext ``.pot`` template, and optionally generates an
English ``.po`` file with auto-translations.

Usage::

    python tools/i18n/extract_i18n.py                    # -> locale/omnicrawler-gui.pot
    python tools/i18n/extract_i18n.py --gen-po en_US     # -> locale/en_US/LC_MESSAGES/
"""

from __future__ import annotations

import argparse
import ast
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
GUI_DIR = PROJECT_ROOT / "src" / "omnicrawler" / "gui"
LOCALE_DIR = PROJECT_ROOT / "locale"


def _iter_py_files(root: Path) -> list[Path]:
    return sorted(
        p for p in root.rglob("*.py")
        if "__pycache__" not in str(p) and p.stem != "__init__"
    )


def _extract_strings(filepath: Path) -> list[tuple[int, str]]:
    """Parse *filepath* and return (lineno, msgid) pairs for _() calls."""
    results: list[tuple[int, str]] = []
    try:
        tree = ast.parse(filepath.read_text(encoding="utf-8"))
    except SyntaxError:
        return results

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func_id = _get_func_name(node.func)
            if func_id not in ("_", "ngettext"):
                continue
            if not node.args:
                continue
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                s = first.value.strip()
                if s:
                    results.append((first.lineno, s))
    return results


def _get_func_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _escape_msgid(text: str) -> str:
    """按 gettext 规范转义 ``.pot`` 条目文本（C-#4）。

    此前只转义双引号，换行 / 反斜杠原样写入模板，产生未闭合 ``msgid`` 行，
    标准 gettext 工具（polib / ``msgfmt -c``）无法解析。这里先反斜杠再转义
    其它字符，避免二次转义；换行压成字面 ``\\n`` 单行形式。
    """
    return (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )


def generate_pot(output: Path) -> int:
    """Generate .pot template. Returns number of unique strings."""
    seen: dict[str, list[tuple[Path, int]]] = {}
    for py_file in _iter_py_files(GUI_DIR):
        for lineno, msgid in _extract_strings(py_file):
            seen.setdefault(msgid, []).append((py_file, lineno))

    output.parent.mkdir(parents=True, exist_ok=True)
    with open(output, "w", encoding="utf-8") as f:
        f.write("# OmniCrawler GUI translation template\n")
        f.write("#\n")
        f.write('msgid ""\n')
        f.write('msgstr ""\n')
        f.write('"Content-Type: text/plain; charset=UTF-8\\n"\n\n')

        for msgid in sorted(seen, key=lambda text: (text.casefold(), text)):
            locations = seen[msgid]
            for loc_file, loc_line in locations[:3]:
                rel = loc_file.relative_to(PROJECT_ROOT).as_posix()
                f.write(f"#: {rel}:{loc_line}\n")
            f.write(f'msgid "{_escape_msgid(msgid)}"\n')
            f.write('msgstr ""\n\n')

    return len(seen)


def dynamic_message_locations(root: Path) -> list[tuple[Path, int]]:
    """List f-strings gettext receives after interpolation, so they can be migrated."""
    locations = []
    for path in _iter_py_files(root):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _get_func_name(node.func) not in ("_", "ngettext"):
                continue
            arguments = node.args[:2] if _get_func_name(node.func) == "ngettext" else node.args[:1]
            if any(isinstance(argument, ast.JoinedStr) for argument in arguments):
                locations.append((path, node.lineno))
    return sorted(locations)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list-dynamic", action="store_true", help="List f-strings that need static gettext keys")
    args = parser.parse_args()
    if args.list_dynamic:
        for filepath, line in dynamic_message_locations(GUI_DIR):
            print(f"{filepath.relative_to(PROJECT_ROOT).as_posix()}:{line}")
    else:
        pot_path = LOCALE_DIR / "omnicrawler-gui.pot"
        count = generate_pot(pot_path)
        print(f"Extracted {count} unique strings -> {pot_path}")
