"""Exercise the source's checkbox load/save block without importing Qt."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnicrawler.core.ai_env import (
    explicit_ai_privacy,
    load_ai_privacy,
    save_ai_config_sidecar,
)

_SOURCE = Path(__file__).resolve().parents[3] / "src/omnicrawler/gui/views/ai_service_center.py"
_FLAGS = ("allow_page_text", "allow_pdf_content", "allow_screenshots", "allow_cookies")


class _Checkbox:
    def __init__(self):
        self.checked = False

    def setChecked(self, value):
        assert type(value) is bool
        self.checked = value

    def isChecked(self):
        return self.checked


def _load_save_blocks():
    tree = ast.parse(_SOURCE.read_bytes(), filename=str(_SOURCE))
    methods = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    populate = methods["_populate_from_config"].body

    def assigns(node, name):
        return isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        )

    privacy_start, = (i for i, node in enumerate(populate) if assigns(node, "privacy"))
    budget_start, = (i for i, node in enumerate(populate) if assigns(node, "budget"))
    load = populate[privacy_start:budget_start]
    assert len(load) == 1 + len(_FLAGS)

    def writes_privacy(node):
        return isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Attribute)
            and target.value.attr == "_ai_config"
            and isinstance(target.slice, ast.Constant)
            and target.slice.value == "privacy"
            for target in node.targets
        )

    persist, = (node for node in ast.walk(methods["_save_and_accept"]) if writes_privacy(node))

    return (
        compile(ast.Module(body=load, type_ignores=[]), str(_SOURCE), "exec"),
        compile(ast.Module(body=[persist], type_ignores=[]), str(_SOURCE), "exec"),  # type: ignore[list-item]
    )


@pytest.mark.parametrize(
    "document, expected",
    [
        ({"privacy": {"allow_page_text": "false", "allow_pdf_content": True,
                      "allow_screenshots": 1, "allow_cookies": False}}, (False, True, False, False)),
        ({"privacy": "unsupported"}, (False, False, False, False)),
        ({}, (False, False, False, False)),
        ({"privacy": {"allow_page_text": True, "allow_pdf_content": False,
                      "allow_cookies": True}}, (True, False, False, True)),
    ],
)
def test_saved_checkbox_state_cannot_promote_nonboolean_consent(tmp_path, document, expected):
    read, save = _load_save_blocks()
    qt_before = {name for name in sys.modules if name.startswith("PySide")}
    # Real source blocks, owning stubs and configuration; never instantiate Qt.
    config = {**json.loads(json.dumps(document)), "budget": {"max_cost": 17}}
    page = SimpleNamespace(_ai_config=config, **{f"_{flag}": _Checkbox() for flag in _FLAGS})
    env = {"__builtins__": {}, "self": page, "explicit_ai_privacy": explicit_ai_privacy}
    wanted = dict(zip(_FLAGS, expected, strict=True))
    save_ai_config_sidecar(tmp_path, config)
    assert load_ai_privacy(tmp_path) == wanted

    exec(read, env)  # noqa: S102 - only the selected versioned product statements
    assert {flag: getattr(page, f"_{flag}").isChecked() for flag in _FLAGS} == wanted
    exec(save, env)  # noqa: S102 - no unrelated settings, UI events, or provider routines
    assert config["privacy"] == wanted and config["budget"] == {"max_cost": 17}
    save_ai_config_sidecar(tmp_path, config)
    assert load_ai_privacy(tmp_path) == wanted
    assert {name for name in sys.modules if name.startswith("PySide")} == qt_before
