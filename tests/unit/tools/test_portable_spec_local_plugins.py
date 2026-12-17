"""K76: Portable specs may select the public local-plugin README, not user plugins."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SPECS = [
    "packaging/OmniCrawler-Standard.spec",
    "packaging/OmniCrawler-Linux.spec",
    "packaging/OmniCrawler-macOS.spec",
]
_README_DATA = "(str(project_root / 'plugins' / 'README.md'), 'plugins')"


def _plugin_data_source(spec: str) -> Path:
    """Parse declarations without importing PyInstaller or executing the spec."""
    parsed = ast.parse(spec)
    data_lists = [
        node.value
        for node in parsed.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "datas" for target in node.targets)
    ]
    assert len(data_lists) == 1 and isinstance(data_lists[0], ast.List)
    data_items = [
        node
        for node in data_lists[0].elts
        if isinstance(node, ast.Tuple)
        and any(
            isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and part.value.replace("\\", "/").split("/", 1)[0] == "plugins"
            for part in ast.walk(node)
        )
    ]
    assert [ast.unparse(node) for node in data_items] == [_README_DATA], (
        "Portable local plugins must contain only the designated public README"
    )
    named_plugins = [
        node
        for node in ast.walk(parsed)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.replace("\\", "/").split("/", 1)[0] == "plugins"
    ]
    assert len(named_plugins) == 2, "Unexpected separate local plugin include rule"
    return Path("plugins", "README.md")


@pytest.mark.parametrize("relative", _SPECS)
def test_portable_spec_only_includes_public_plugin_readme(relative, tmp_path):
    spec = (_REPO_ROOT / relative).read_text(encoding="utf-8")
    assert (_REPO_ROOT / "plugins" / "README.md").is_file()

    local = tmp_path / "plugins"
    local.mkdir()
    public = local / "README.md"
    public.write_text("Public documentation", encoding="utf-8")
    example_state = local / "qa-private-like-sentinel.json"
    example_state.write_text('{"synthetic": true}', encoding="utf-8")

    selected = tmp_path / _plugin_data_source(spec)
    assert selected == public and selected.is_file()
    assert selected != example_state
    rejected = spec.replace(
        '(str(project_root / "plugins" / "README.md"), "plugins")',
        '(str(project_root / "plugins"), "plugins")',
        1,
    )
    assert rejected != spec
    with pytest.raises(AssertionError, match="only the designated public README"):
        _plugin_data_source(rejected)
