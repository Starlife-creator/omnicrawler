"""The market button distinguishes sample availability from native-preview capabilities."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from omnicrawler.gui.views.template_market import TemplateMarketView


class _Button:
    def __init__(self):
        self.enabled = None
        self.tip = ""

    def setEnabled(self, value):
        self.enabled = value

    def setToolTip(self, value):
        self.tip = value

    def setText(self, value):
        pass


@pytest.mark.parametrize(
    "descriptor,enabled,message",
    [
        (None, False, "没有固定样本"),
        ({"url": "https://example.invalid/demo"}, True, ""),
        ({"url": "https://example.invalid/demo", "verification_kind": "builtin_processor"}, True, ""),
        ({"url": "https://example.invalid/demo", "verification_kind": "specialized"}, False, "专项离线"),
        ({"url": "https://example.invalid/demo", "verification_kind": "new-unknown"}, False, "不受支持"),
    ],
)
def test_market_sample_button_reports_route_without_running_sample(tmp_path, descriptor, enabled, message):
    tid = "fixture/demo"
    if descriptor is not None:
        sample = tmp_path / tid / "sample"
        sample.mkdir(parents=True)
        (sample / "fixture.json").write_text(json.dumps(descriptor), encoding="utf8")
        (sample / "body.txt").write_text("unused", encoding="utf8")
        (sample / "expected.json").write_text("[]", encoding="utf8")
    host = SimpleNamespace(
        _selected_id=tid,
        _state="ready",
        _catalog={},
        _dest_root=tmp_path,
        _is_installed=lambda _tid: True,
        _entry_of=lambda _tid: {"id": tid, "version": "1.0.0", "compatible_core": ">=1.0.0"},
        _install_btn=_Button(),
        _uninstall_btn=_Button(),
        _verify_btn=_Button(),
        _trial_btn=_Button(),
    )
    TemplateMarketView._update_action_buttons(host)
    assert host._trial_btn.enabled is enabled
    assert message in host._trial_btn.tip
