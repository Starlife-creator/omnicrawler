"""Monitor revisit advice comes from the project plugin before_fetch hooks."""

from __future__ import annotations

from types import SimpleNamespace

from omnicrawler.plugins import revisit_advice
from omnicrawler.plugins.plugin_registry import Registry


def test_advisor_emits_before_fetch_with_request_pipeline_and_state(tmp_path, monkeypatch) -> None:
    seen: list[dict] = []
    registry = Registry()

    def before_fetch(**context):
        seen.append(context)
        return {"handled": True, "fetch_advice": {"action": "conditional_revalidate", "reason": "prior"}}

    registry.register_hook("before_fetch", before_fetch)
    monkeypatch.setattr("omnicrawler.pipeline.build_registry", lambda config: registry)
    config = SimpleNamespace(workspace=tmp_path / "work")
    advise, close = revisit_advice.build_plugin_revisit_advisor(config)
    try:
        advice = advise("https://example.test/notice")
    finally:
        close()
    assert advice == {"action": "conditional_revalidate", "reason": "prior"}
    assert len(seen) == 1
    context = seen[0]
    assert context["request"].url == "https://example.test/notice"
    assert context["request"].kind == "page"
    assert context["pipeline"].config is config
    assert context["pipeline"].state is not None
    assert context["run_id"] == "monitor-revisit"


def test_advisor_returns_none_when_no_plugin_proposes_a_bounded_action(tmp_path, monkeypatch) -> None:
    registry = Registry()
    registry.register_hook("before_fetch", lambda **context: {"handled": True, "fetch_advice": {"action": "unknown"}})
    monkeypatch.setattr("omnicrawler.pipeline.build_registry", lambda config: registry)
    advise, close = revisit_advice.build_plugin_revisit_advisor(SimpleNamespace(workspace=tmp_path / "work"))
    try:
        assert advise("https://example.test/notice") is None
    finally:
        close()
