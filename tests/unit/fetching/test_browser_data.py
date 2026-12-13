import json

import pytest

from omnicrawler.fetching.browser_data import collect_virtual_items, wait_for_data


def frame(ids, *, ended=False, loading=False):
    return {"items": [{"id": str(value), "text": str(value), "html": f'<article data-id="{value}">{value}</article>'} for value in ids],
            "loading": loading, "ended": ended}


def reader(frames):
    values = iter(frames)
    last = frames[-1]
    def read(expression):
        if "const cfg=" in expression:
            return next(values, last)
        if "container.innerHTML=" in expression:
            markup = json.JSONDecoder().raw_decode(expression.split("container.innerHTML=")[1])[0]
            return f'<div id="list">{markup}</div>'
        return True
    return read


def test_readiness_requires_new_data_and_completed_loading():
    read = reader([frame(["Loading"], loading=True), frame(["Loading"]), frame(["Ready"])])
    result = wait_for_data(read, {"selector": "article", "text_not": "Loading", "stable_ms": 0})
    assert result["state"] == "ready" and result["completeness"] == "unknown"


def test_readiness_timeout_and_cancellation_never_pass():
    with pytest.raises(TimeoutError):
        wait_for_data(reader([frame([])]), {"selector": "article", "timeout_ms": 1, "stable_ms": 0})
    with pytest.raises(InterruptedError):
        wait_for_data(lambda expression: pytest.fail("cancelled wait read DOM"), {"selector": "article"}, should_stop=lambda: True)


def test_virtual_collection_retains_items_evicted_from_dom_and_requires_a_declared_end():
    config = {"item_selector": "article", "container_selector": "#list", "identity_attribute": "data-id", "pause_ms": 1,
              "max_steps": 4, "end_selector": "#end", "stagnant_steps": 2}
    html, status = collect_virtual_items(reader([frame([1, 2]), frame([2, 3], ended=True)]), config, maximum_bytes=10000)
    assert all(f'data-id="{value}"' in html for value in (1, 2, 3))
    assert html.count('data-id="2"') == 1
    assert status["completeness"] == "complete" and status["records_collected"] == 3
    _html, status = collect_virtual_items(reader([frame([1])]), config, maximum_bytes=10000)
    assert status["completeness"] == "partial" and status["stop_reason"] == "no_progress"


def test_empty_declared_end_and_budget_do_not_claim_complete():
    config = {"item_selector": "article", "container_selector": "#list", "identity_attribute": "data-id", "pause_ms": 1,
              "max_steps": 1, "end_selector": "#end", "max_items": 1}
    _, status = collect_virtual_items(reader([frame([], ended=True)]), config, maximum_bytes=10000)
    assert status["completeness"] == "partial"
    _, status = collect_virtual_items(reader([frame([1, 2], ended=True)]), config, maximum_bytes=10000)
    assert status["completeness"] == "partial" and status["stop_reason"] == "collection_budget_exhausted"


@pytest.mark.parametrize("ids,ended,loading,expected,reason", [
    ([1], True, False, 2, "expected_count_not_reached"),
    ([1, 2], True, False, 1, "expected_count_exceeded"),
    ([1, 2], False, False, 2, "step_limit"),
    ([1, 2], True, True, 2, "step_limit"),
])
def test_virtual_collection_requires_consistent_count_and_end(ids, ended, loading, expected, reason):
    config = {"item_selector": "article", "container_selector": "#list", "identity_attribute": "data-id",
              "max_steps": 1, "pause_ms": 1, "end_selector": "#end", "expected_count": expected}
    _, status = collect_virtual_items(reader([frame(ids, ended=ended, loading=loading)]), config, maximum_bytes=10000)
    assert status["completeness"] == "partial" and status["stop_reason"] == reason


@pytest.mark.parametrize("with_end,ids,allow_empty", [(True, [1, 2], False), (False, [1, 2], False), (True, [], True)])
def test_virtual_collection_accepts_satisfied_declarations(with_end, ids, allow_empty):
    config = {"item_selector": "article", "container_selector": "#list", "identity_attribute": "data-id",
              "max_steps": 1, "pause_ms": 1, "expected_count": len(ids), "allow_empty": allow_empty}
    if with_end:
        config["end_selector"] = "#end"
    _, status = collect_virtual_items(reader([frame(ids, ended=with_end)]), config, maximum_bytes=10000)
    assert status["completeness"] == "complete"


def _collection_clock(monkeypatch):
    from types import SimpleNamespace

    from omnicrawler.fetching import browser_data

    sleeps = []
    monkeypatch.setattr(browser_data, "time", SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleeps.append))
    return sleeps


_BUSY_LIST = {"item_selector": "article", "container_selector": "#list", "identity_attribute": "data-id",
              "hidden_selector": "#busy", "end_selector": "#end", "max_steps": 2, "timeout_ms": 500}


@pytest.mark.parametrize("overrides,expected", [({}, 0), ({"pause_ms": 180}, 0.18)])
def test_virtual_progress_can_finish_early_but_respects_explicit_pause(monkeypatch, overrides, expected):
    sleeps = _collection_clock(monkeypatch)
    read = reader([frame([1]), frame([2], ended=True)])
    html, status = collect_virtual_items(read, {**_BUSY_LIST, **overrides}, maximum_bytes=10000)
    assert status["stop_reason"] == "declared_end" and status["records_collected"] == 2
    assert html.count("<article") == 2
    assert sum(sleeps) == pytest.approx(expected)


def test_loading_frames_do_not_consume_steps_or_capture_transient_rows(monkeypatch):
    sleeps = _collection_clock(monkeypatch)
    pending = frame([2], loading=True, ended=True)
    pending["items"][0]["html"] = "<article>Pending</article>"
    read = reader([frame([1]), pending, pending, frame([2], ended=True)])
    html, status = collect_virtual_items(read, {**_BUSY_LIST, "stagnant_steps": 1}, maximum_bytes=10000)
    assert status["stop_reason"] == "declared_end" and status["records_collected"] == 2
    assert "Pending" not in html and 'data-id="2"' in html
    assert 0 < sum(sleeps) < 0.5


def test_loading_timeout_only_keeps_previously_ready_rows(monkeypatch):
    sleeps = _collection_clock(monkeypatch)
    read = reader([frame([1]), frame(["Pending"], loading=True, ended=True)])
    html, status = collect_virtual_items(read, {**_BUSY_LIST, "timeout_ms": 125}, maximum_bytes=10000)
    assert status["completeness"] == "partial" and status["stop_reason"] == "timeout"
    assert status["records_collected"] == 1 and "Pending" not in html and 'data-id="1"' in html
    assert sum(sleeps) == pytest.approx(0.125)


@pytest.mark.parametrize("overrides", [{}, {"pause_ms": 400}])
def test_virtual_wait_is_interruptible_even_inside_one_scroll(monkeypatch, overrides):
    sleeps = _collection_clock(monkeypatch)
    read = reader([frame([1]), frame([2], loading=True)])
    with pytest.raises(InterruptedError, match="cancelled"):
        collect_virtual_items(read, {**_BUSY_LIST, **overrides}, maximum_bytes=10000, should_stop=lambda: bool(sleeps))
    assert 0 < sum(sleeps) <= 0.05


def test_changed_identity_outside_loading_is_still_a_conflict(monkeypatch):
    _collection_clock(monkeypatch)
    changed = frame([1], ended=True)
    changed["items"][0]["html"] = "<article>Changed</article>"
    html, status = collect_virtual_items(reader([frame([1]), changed]), _BUSY_LIST, maximum_bytes=10000)
    assert status["stop_reason"] == "identity_content_changed" and status["completeness"] == "partial"
    assert "Changed" not in html


def test_previous_ids_can_remain_until_scroll_event_runs(monkeypatch):
    sleeps = _collection_clock(monkeypatch)
    read = reader([frame([1]), frame([1]), frame([2], ended=True)])
    _, status = collect_virtual_items(read, {**_BUSY_LIST, "stagnant_steps": 1}, maximum_bytes=10000)
    assert status["stop_reason"] == "declared_end" and status["records_collected"] == 2
    assert 0 < sum(sleeps) < 0.1


def test_absent_loading_signal_preserves_default_settling_time(monkeypatch):
    sleeps = _collection_clock(monkeypatch)
    config = {key: value for key, value in _BUSY_LIST.items() if key != "hidden_selector"}
    _, status = collect_virtual_items(reader([frame([1]), frame([2], ended=True)]), config, maximum_bytes=10000)
    assert status["stop_reason"] == "declared_end" and sum(sleeps) == pytest.approx(0.1)


def test_cancel_during_dom_read_prevents_accepting_the_final_frame():
    cancelled = False

    def read(expression):
        nonlocal cancelled
        assert "const cfg=" in expression, "cancelled collection must not re-read the document"
        cancelled = True
        return frame([1], ended=True)

    with pytest.raises(InterruptedError, match="cancelled"):
        collect_virtual_items(read, _BUSY_LIST, maximum_bytes=10000, should_stop=lambda: cancelled)


def test_late_final_frame_cannot_override_the_deadline(monkeypatch):
    sleeps = _collection_clock(monkeypatch)
    original = reader([frame([1], ended=True)])

    def read(expression):
        if "const cfg=" in expression:
            sleeps.append(0.51)
        return original(expression)

    _, status = collect_virtual_items(read, _BUSY_LIST, maximum_bytes=10000)
    assert status["stop_reason"] == "timeout" and status["records_collected"] == 0


def test_readiness_checks_deadline_and_cancellation_after_the_driver_returns(monkeypatch):
    sleeps = _collection_clock(monkeypatch)
    config = {"selector": "article", "timeout_ms": 50, "stable_ms": 0}

    def late_read(_expr):
        sleeps.append(0.06)
        return frame([1])

    with pytest.raises(TimeoutError):
        wait_for_data(late_read, config)
    sleeps.clear()
    with pytest.raises(InterruptedError):
        wait_for_data(late_read, config, should_stop=lambda: bool(sleeps))


def test_collection_error_trumps_a_premature_end_and_omits_failed_rows(monkeypatch):
    _collection_clock(monkeypatch)
    bad = {**frame([2], ended=True), "failed": True}
    html, status = collect_virtual_items(reader([frame([1]), bad]), {**_BUSY_LIST, "error_selector": "#error"},
                                         maximum_bytes=10000)
    assert status["stop_reason"] == "declared_error" and status["completeness"] == "partial"
    assert 'data-id="1"' in html and 'data-id="2"' not in html


@pytest.mark.parametrize("template", ["generic/infinite-scroll", "recipes/ecommerce-price-tracker"])
def test_builtin_scroll_templates_choose_declared_progress_without_fixed_sleeps(template):
    from omnicrawler.templates.template_catalog import bundled_template_catalog

    browser = bundled_template_catalog().render(template, {"seed_url": "https://example.invalid/"})["browser"]
    assert browser["readiness"]["scroll_progress"] is True and browser["wait_until"] == "domcontentloaded"
    assert browser["actions"][-1]["action"] == "scroll_bottom"
    assert all(action["action"] != "wait_ms" and "pause_ms" not in action for action in browser["actions"])


def test_scroll_wait_keeps_explicit_pauses_and_ignores_reordering(monkeypatch):
    from omnicrawler.fetching.browser_engines import run_actions

    sleeps = _collection_clock(monkeypatch)
    events = []

    class Engine:
        def scroll_bottom(self, action):
            events.append((action.pause_ms, action.times))

        def wait_ms(self, action):
            events.append(("wait", action.value))

    config = {"selector": "article", "scroll_progress": True, "identity_attribute": "data-id",
              "progress_timeout_ms": 100, "stable_ms": 0, "end_selector": "#end"}
    run_actions([{"action": "wait_ms", "value": 120}, {"action": "scroll_bottom", "pause_ms": 350, "times": 3}],
                Engine(), read=reader([frame([1], ended=True)]), readiness=config)
    assert events == [("wait", "120"), (350, 3)]
    result = run_actions([{"action": "scroll", "value": "3"}], Engine(),
                         read=reader([frame([1, 2]), frame([2, 1])]), readiness=config)
    assert events[-1] == (0, 1)
    assert result == {"state": "ready", "completeness": "partial", "records_visible": 2,
                      "stop_reason": "no_progress", "scrolls": 1}
    assert sum(sleeps) == pytest.approx(0.1)


def test_shared_deadline_is_not_restarted_for_the_collection(monkeypatch):
    from omnicrawler.fetching.browser_data import render_deadline

    sleeps = _collection_clock(monkeypatch)
    deadline = render_deadline({"render_timeout_ms": 270}, 30)
    sleeps.append(0.12)  # Navigation already cost 120 ms.
    wait_for_data(reader([frame([1])]), {"selector": "article", "stable_ms": 100}, deadline=deadline)
    _, result = collect_virtual_items(reader([frame([1], loading=True)]), _BUSY_LIST,
                                      maximum_bytes=10000, deadline=deadline)
    assert result["stop_reason"] == "timeout" and sum(sleeps) == pytest.approx(0.27)


def test_lazy_field_can_require_a_scroll_but_is_mandatory_before_accepting(monkeypatch):
    _collection_clock(monkeypatch)
    attempts = []
    replies = []
    frames = iter([{**frame([1]), "pending": True}, {**frame([1]), "pending": True}, frame([1])])

    def act():
        attempts.append("scroll")
        replies.append({"url": "https://example.invalid/inventory", "status": 200})

    result = wait_for_data(lambda _: next(frames), {
        "selector": "article", "required_selector": "b", "stable_ms": 0,
        "identity_attribute": "data-id", "response_url": "*/inventory",
    }, responses=replies, scroll=act, steps=1)
    assert attempts == ["scroll"] and result["stop_reason"] == "step_limit"
    assert result["completeness"] == "unknown"


def test_browser_deadline_is_explicit_and_cannot_shift_an_old_plan(tmp_path):
    from omnicrawler.core.config import load_config, validate_config

    path = tmp_path / "task.yaml"
    path.write_text("project: {name: test, workspace: work}\nsource: {seeds: [https://example.invalid/]}\n")
    config = load_config(path)
    browser = config.section("browser")
    assert "render_timeout_ms" not in browser
    browser["render_timeout_ms"] = 1000
    assert not validate_config(config, strict=True)[0]
    for invalid in (0, False, 120001, 3.5, "100"):
        browser["render_timeout_ms"] = invalid
        assert any("render_timeout_ms" in message for message in validate_config(config)[0])
    browser["readiness"] = {"selector": "article", "scroll_progress": True}
    browser["collection"] = {"item_selector": "article"}
    assert any("scroll_progress" in message for message in validate_config(config)[0])
