"""Explicit signed subscriptions select actual callbacks; legacy broadcasts remain unchanged."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline.core import Pipeline
from omnicrawler.plugins import signing
from omnicrawler.plugins.plugin_contracts import CONTRACT2_HOOK_EVENTS
from omnicrawler.plugins.plugin_preflight import _static_plugin_metadata
from omnicrawler.plugins.plugins import Registry, load_local_plugins


def _config(root: Path, plugins=None):
    path = root / "task.json"
    path.write_text(json.dumps({
        "project": {"name":"events","workspace":"work"},
        "source":{"kind":"static_html","seeds":["https://fixture.invalid/"]},
        "plugins": plugins or {}, "egress":{"enabled":False},
    }), encoding="utf-8")
    return load_config(path)


def _source(events=None, roles=("hook",)):
    meta = {"name": "scoped-hook", "version": "1.0.0", "plugin_types": list(roles),
            "permissions": [], "execution_mode": "subprocess", "dependencies": []}
    if events is not None:
        meta["hook_events"] = events
    return f"PLUGIN_METADATA = {meta!r}\ndef handle(operation, payload):\n    return {{}}\n"


@pytest.mark.parametrize(("events", "expected"),
                         [(["before_export"], ("before_export",)), (None, CONTRACT2_HOOK_EVENTS)])
def test_real_strict_loader_registers_only_selected_events(tmp_path, events, expected):
    # Temporary test identity only. No official marketplace key or publication.
    private, public = signing.generate_keypair()
    trust = tmp_path / "test.pub.pem"
    trust.write_bytes(public)
    plugin = tmp_path / "plugins_installed" / "scoped-hook" / "plugin.py"
    plugin.parent.mkdir(parents=True)
    plugin.write_text(_source(events), encoding="utf-8")
    signing.sign_file(plugin, private)
    config = _config(tmp_path, {"trust_public_key":str(trust), "signature_policy":"strict"})
    reg = Registry()
    try:
        load_local_plugins(reg, [str(plugin)], tmp_path, config=config, signature_policy="strict")
        assert tuple(reg.hooks) == expected
        assert all(len(cbs) == 1 for cbs in reg.hooks.values())
    finally:
        reg.close()


@pytest.mark.parametrize(("events", "roles"),
                         [([], ("hook",)), (["on_error","on_error"],("hook",)), (["bogus"],("hook",)),
                          ("before_run",("hook",)), (["on_error"],("processor",))])
def test_bad_subscription_fails_preflight(tmp_path, events, roles):
    with pytest.raises(ValueError, match="hook_events"):
        _static_plugin_metadata(tmp_path/"plugin.py", _source(events, roles))


def test_secondary_on_error_failure_does_not_replace_primary_or_skip_cleanup(tmp_path):
    def fail_primary(**kw):
        raise ValueError("original task error")

    def fail_observer(**kw):
        raise RuntimeError("secondary observer error")

    seen = []
    with Pipeline(_config(tmp_path)) as pipe:
        pipe.registry.register_hook("before_run", fail_primary)
        pipe.registry.register_hook("on_error", fail_observer)
        pipe.registry.register_hook("on_error", lambda **kw: seen.append(kw["error"]))
        # A genuine error with no previous failure must still propagate.
        with pytest.raises(RuntimeError, match="secondary observer error"):
            pipe._emit("on_error", stage="test")
        with pytest.raises(ValueError, match="original task error"):
            pipe.run()
        assert len(seen) == 1 and str(seen[0]) == "original task error"
        assert any(e["path"] == "hook:on_error" and "secondary observer error" in e["error"]
                   for e in pipe.registry.plugin_errors)
        runs = pipe.state.rows("SELECT status, summary_json FROM runs")
        assert len(runs) == 1 and runs[0]["status"] == "failed"
        assert json.loads(runs[0]["summary_json"])["error"] == "original task error"
