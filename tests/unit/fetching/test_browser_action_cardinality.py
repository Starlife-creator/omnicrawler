"""Visibility is a readiness signal; editing an ambiguous element is never safe."""

from types import SimpleNamespace

import pytest

from omnicrawler.fetching.browser_engines import SeleniumAdapter, run_actions


class _Element:
    def __init__(self, visible, name=""):
        self.visible = visible
        self.accessible_name = name
        self.writes = []
        self.visibility_checks = 0

    def is_displayed(self):
        self.visibility_checks += 1
        return self.visible

    def click(self):
        self.writes.append("click")

    def clear(self):
        self.writes.append("clear")

    def send_keys(self, value):
        self.writes.append(value)


class _ImmediateWait:
    def __init__(self, driver, timeout):
        self.driver = driver

    def until(self, predicate):
        if result := predicate(self.driver):
            return result
        raise TimeoutError("condition was not met")


class _Adapter(SeleniumAdapter):
    _by_class = SimpleNamespace(CSS_SELECTOR="css selector")
    _wait_class = _ImmediateWait


def _adapter(mapping):
    return _Adapter(SimpleNamespace(find_elements=lambda _by, selector: mapping.get(selector, [])))


def test_wait_accepts_any_visible_match_even_when_the_first_is_hidden():
    hidden, visible = _Element(False), _Element(True)
    trace = []
    run_actions([{"action": "wait_for", "selector": ".row"}], _adapter({".row": [hidden, visible]}), trace=trace)
    assert hidden.visibility_checks and visible.visibility_checks
    assert trace[0]["status"] == "succeeded"


@pytest.mark.parametrize("elements", [[], [_Element(False), _Element(False)]], ids=["absent", "all-hidden"])
def test_wait_does_not_report_presence_as_visibility(elements):
    trace = []
    with pytest.raises(RuntimeError, match="wait_for"):
        run_actions([{"action": "wait_for", "selector": ".row"}], _adapter({".row": elements}), trace=trace)
    assert trace[0]["status"] == "failed"


@pytest.mark.parametrize("action", ["click", "fill"])
def test_ambiguous_mutations_fail_before_writing_even_if_only_one_match_is_visible(action):
    hidden, visible, fallback = _Element(False), _Element(True), _Element(True)
    trace = []
    with pytest.raises(RuntimeError, match="2"):
        run_actions(
            [{"action": action, "selector": ".row", "selectors": [".fallback"], "value": "sample"}],
            _adapter({".row": [hidden, visible], ".fallback": [fallback]}), trace=trace,
        )
    assert hidden.writes == visible.writes == fallback.writes == []
    assert trace[0]["status"] == "failed"


def test_single_named_or_fallback_target_remains_editable():
    cancel, save = _Element(True, "Cancel"), _Element(True, "Save")
    adapter = _adapter({'[role="button"]': [cancel, save], ".fallback": [save]})
    run_actions([
        {"action": "click", "role": "button", "name": "Save"},
        {"action": "fill", "selector": ".absent", "selectors": [".fallback"], "value": "sample"},
    ], adapter)
    assert not cancel.writes
    assert save.writes == ["click", "clear", "sample"]
