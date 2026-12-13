"""Bounded data readiness and virtual-list collection, shared by browser engines."""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from fnmatch import fnmatch
from hashlib import sha256
from pathlib import Path
from typing import Any

from ..core.errors import TaskStoppedError
from ..runtime.run_control import RunControl

Reader = Callable[[str], Any]


def _integer(config: dict[str, Any], name: str, default: int, minimum: int, maximum: int) -> int:
    value = config.get(name, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"browser data {name} must be between {minimum} and {maximum}")
    return value


def render_deadline(config: dict[str, Any], outer_seconds: float) -> float:
    """One cooperative budget across navigation, actions, readiness and collection."""
    readiness = config.get("readiness")
    if isinstance(readiness, dict) and readiness.get("scroll_progress") and config.get("collection"):
        raise ValueError("browser scroll progress and collection are mutually exclusive")
    if config.get("render_timeout_ms") is not None:
        outer_seconds = min(outer_seconds, _integer(config, "render_timeout_ms", 0, 1, 120000) / 1000)
    return time.monotonic() + outer_seconds


def remaining_ms(deadline: float) -> int:
    remaining = int((deadline - time.monotonic()) * 1000)
    if remaining <= 0:
        raise TimeoutError("browser render deadline exceeded")
    return remaining


def render_stop(workspace: Path, discarded: Callable[[], bool] | None = None) -> Callable[[], bool]:
    control = RunControl(workspace)

    def stopped() -> bool:
        if discarded and discarded():
            return True
        if control.read().get("stop_requested"):
            # The pipeline can distinguish a user stop from a failed URL.
            raise TaskStoppedError("browser render cancelled")
        return False

    return stopped


def _snapshot_expression(config: dict[str, Any]) -> str:
    return "(() => { const cfg=" + json.dumps(config) + ";" + """
      const visible=e=>!!e && e.getClientRects().length>0 && getComputedStyle(e).visibility!=='hidden';
      const marked=key=>!!cfg[key] && visible(document.querySelector(cfg[key]));
      const rows=[...document.querySelectorAll(cfg.item_selector || cfg.selector)];
      const cursor=cfg.cursor_selector?document.querySelector(cfg.cursor_selector):null;
      const loading=marked('hidden_selector');
      const pending=!!cfg.required_selector && rows.some(e=>{
        const text=e.querySelector(cfg.required_selector)?.textContent?.trim();
        return !text || text===cfg.text_not;
      });
      const items=(loading || pending) && cfg.container_selector?[]:rows;
      return {items:items.map(e=>({id:cfg.identity_attribute?e.getAttribute(cfg.identity_attribute):null,
                                  html:cfg.container_selector?e.outerHTML:undefined,text:e.textContent})),
              loading, pending, failed:marked('error_selector'), ended:marked('end_selector'),
              cursor:cursor?.textContent?.trim() || null};
    })()"""


def wait_for_data(read: Reader, config: dict[str, Any], *, responses: list[dict[str, Any]] | None = None,
                  should_stop: Callable[[], bool] | None = None, deadline: float | None = None,
                  scroll: Callable[[], None] | None = None, steps: int = 0) -> dict[str, Any]:
    if not config:
        return {"state": "undeclared", "completeness": "unknown"}
    if not isinstance(config.get("selector"), str) or not config["selector"].strip():
        raise ValueError("browser readiness requires a selector")
    timeout = _integer(config, "timeout_ms", 10000, 1, 120000) / 1000
    stable = _integer(config, "stable_ms", 250, 0, 10000) / 1000
    minimum = _integer(config, "min_count", 1, 0, 25000)
    interval = _integer(config, "progress_timeout_ms", 1000, 1, 120000) / 1000
    deadline = min(deadline if deadline is not None else float("inf"), time.monotonic() + timeout)
    signature, since = None, time.monotonic()
    expression = _snapshot_expression(config)
    seen: set[bytes] = set()
    cursors: set[bytes] = set()
    advanced = 0
    awaiting_fields = False
    settle_until = deadline

    def check() -> None:
        if should_stop and should_stop():
            raise InterruptedError("browser data wait cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError("browser data readiness conditions were not met")

    while True:
        check()
        snapshot = read(expression)
        check()
        items = snapshot["items"]
        cursor = snapshot.get("cursor")
        if snapshot.get("failed"):
            raise ValueError("browser data error marker visible")
        pending = bool(snapshot.get("pending"))
        current = ([(item["id"], item["text"]) for item in items], cursor, snapshot["loading"], pending, snapshot.get("ended"))
        if current != signature:
            signature, since = current, time.monotonic()
        response_pattern = config.get("response_url")
        response_ready = not response_pattern or any(
            fnmatch(str(item.get("url", "")), str(response_pattern)) and 200 <= int(item.get("status", 0)) < 300
            for item in responses or []
        )
        text_ready = "text_not" not in config or " ".join(str(item["text"]).strip() for item in items) != config["text_not"]
        # Some required values (or the matching response) are themselves
        # lazy-loaded. Observe the rows first; never require the effect before
        # its trigger. A pre-existing end marker still has to satisfy the fields.
        initial = scroll is not None and not advanced and not snapshot.get("ended")
        fields_ready = response_ready and text_ready and not pending
        if (len(items) >= minimum and not snapshot["loading"] and (fields_ready or initial)
                and time.monotonic() - since >= stable):
            check()
            result = {"state": "ready", "records_visible": len(items), "completeness": "unknown"}
            if scroll is None:
                return result
            # Observe the initial business state before dispatch. Reordering
            # rows or a background response is not a new batch.
            values = [item["id"] if config.get("identity_attribute") else item["text"] for item in items]
            if config.get("identity_attribute") and any(not isinstance(i, str) or not i.strip() for i in values):
                raise ValueError("browser scroll item has no stable identity")
            ids = {sha256(str(value).encode("utf-8", "surrogatepass")).digest() for value in values}
            cursor_key = sha256(cursor.encode("utf-8", "surrogatepass")).digest() if cursor else None
            changed = not advanced or awaiting_fields or bool(ids - seen) or bool(cursor_key and cursor_key not in cursors)
            if snapshot["ended"]:
                return {**result, "stop_reason": "declared_end", "scrolls": advanced}
            if changed and advanced < steps:
                seen.update(ids)
                if cursor_key:
                    cursors.add(cursor_key)
                if len(seen) > 25000 or len(cursors) > 1000:
                    raise ValueError("browser scroll observation budget exceeded")
                awaiting_fields = not fields_ready
                scroll()
                check()
                advanced += 1
                settle_until = min(deadline, time.monotonic() + interval)
                continue
            if changed or time.monotonic() >= settle_until:
                return {**result, "stop_reason": "step_limit" if changed else "no_progress", "scrolls": advanced,
                        "completeness": "partial" if config.get("end_selector") else "unknown"}
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))


def collect_virtual_items(read: Reader, config: dict[str, Any], *, maximum_bytes: int,
                          should_stop: Callable[[], bool] | None = None,
                          deadline: float | None = None) -> tuple[str, dict[str, Any]]:
    for name in ("item_selector", "container_selector", "identity_attribute"):
        if not isinstance(config.get(name), str) or not config[name].strip():
            raise ValueError(f"browser collection requires {name}")
    steps = _integer(config, "max_steps", 100, 1, 1000)
    maximum_items = _integer(config, "max_items", 10000, 1, 25000)
    timeout = _integer(config, "timeout_ms", 20000, 1, 120000) / 1000
    pause = _integer(config, "pause_ms", 100, 1, 5000) / 1000
    stagnant_limit = _integer(config, "stagnant_steps", 10, 1, 100)
    expected = config.get("expected_count")
    if expected is not None and (type(expected) is not int or not 0 <= expected <= maximum_items):
        raise ValueError("browser collection expected_count is out of bounds")
    captured: dict[str, str] = {}
    total_bytes, stagnant = 0, 0
    reason, complete = "step_limit", False
    deadline = min(deadline if deadline is not None else float("inf"), time.monotonic() + timeout)
    expression = _snapshot_expression(config)
    has_loading_signal = bool(config.get("hidden_selector") or config.get("required_selector"))
    fixed_pause = "pause_ms" in config or not has_loading_signal

    def check_stopped() -> None:
        if should_stop and should_stop():
            raise InterruptedError("browser collection cancelled")

    def ready_frame(*, after_scroll: bool) -> dict[str, Any] | None:
        # A recycling list can expose the next IDs and even its end marker
        # before the fields are filled. Busy frames are not observations.
        settle_until = min(deadline, time.monotonic() + pause) if after_scroll else 0.0
        while True:
            check_stopped()
            now = time.monotonic()
            if now >= deadline:
                break
            if fixed_pause and now < settle_until:
                time.sleep(min(0.05, settle_until - now))
                continue
            frame = read(expression)
            check_stopped()
            now = time.monotonic()
            if now >= deadline:
                break
            if frame.get("failed"):
                return frame
            if has_loading_signal and (frame["loading"] or frame.get("pending")):
                time.sleep(min(0.05, deadline - now))
            elif now < settle_until and not frame["ended"] and all(item.get("id") in captured for item in frame["items"]):
                # No progress yet: allow the scroll event its original bounded
                # settling interval. New IDs need no additional implicit pause.
                time.sleep(min(0.025, settle_until - now))
            else:
                return frame
        return None

    for step in range(steps):
        snapshot = ready_frame(after_scroll=step > 0)
        if snapshot is None:
            reason = "timeout"
            break
        if snapshot.get("failed"):
            reason = "declared_error"
            break
        progress = False
        for item in snapshot["items"]:
            identity = item.get("id")
            if not isinstance(identity, str) or not identity.strip():
                raise ValueError("virtual-list item has no stable identity")
            markup = str(item["html"])
            if identity in captured:
                if captured[identity] != markup:
                    reason = "identity_content_changed"
                    break
                continue
            if len(captured) >= maximum_items or total_bytes + len(markup.encode()) > maximum_bytes:
                reason = "collection_budget_exhausted"
                break
            captured[identity] = markup
            total_bytes += len(markup.encode())
            progress = True
        if reason in {"identity_content_changed", "collection_budget_exhausted"}:
            break
        if expected is not None and len(captured) > expected:
            reason = "expected_count_exceeded"
            break
        if not snapshot["loading"] and snapshot["ended"] and expected is not None and len(captured) != expected:
            reason = "expected_count_not_reached"
            break
        declared_end = snapshot["ended"] if config.get("end_selector") else expected is not None and len(captured) == expected
        if not snapshot["loading"] and declared_end and (captured or config.get("allow_empty") is True):
            reason, complete = "declared_end", True
            break
        stagnant = 0 if progress else stagnant + 1
        if stagnant >= stagnant_limit:
            reason = "no_progress"
            break
        if time.monotonic() >= deadline:
            reason = "timeout"
            break
        if step + 1 == steps:
            break
        # Produce a real position change for event-driven lists at their current bottom.
        read("(() => {const e=document.querySelector(" + json.dumps(config["container_selector"]) + ");"
             "if(!e)throw new Error('collection container missing');"
             "e.scrollTop=e.scrollTop>=e.scrollHeight-e.clientHeight-1?Math.max(0,e.scrollTop-1):e.scrollHeight;return true;})()")
    check_stopped()
    markup = "".join(captured.values())
    html = read("(() => {const root=document.documentElement.cloneNode(true);const container=root.querySelector(" +
                json.dumps(config["container_selector"]) + ");if(!container)throw new Error('collection container missing');"
                "container.innerHTML=" + json.dumps(markup) + ";return root.outerHTML;})()")
    check_stopped()
    if not isinstance(html, str) or len(html.encode()) > maximum_bytes:
        raise ValueError("collected browser document exceeds response budget")
    return html, {"completeness": "complete" if complete else "partial", "stop_reason": reason,
                  "records_collected": len(captured), "identity_attribute": config["identity_attribute"]}
