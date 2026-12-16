"""Pure run-limit checks shared by public start and the pipeline."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

STREAM_SOURCE_KINDS = frozenset({"long_poll", "sse", "websocket"})


def page_limit(crawl: Mapping[str, Any], max_pages: int | None) -> int:
    limit = crawl.get("max_pages", 100) if max_pages is None else max_pages
    if type(limit) is not int or limit < 0:
        raise ValueError(f"max_pages 必须是非负整数: {limit}")
    return limit


def stream_limits(source: Mapping[str, Any]) -> tuple[int, float]:
    messages = source.get("max_messages", 100)
    duration = source.get("duration_seconds", 60)
    # Preserve positive integer / numeric strings accepted by legacy YAML.
    if isinstance(messages, str) and messages.strip().isdecimal():
        messages = int(messages)
    if type(messages) is not int or messages <= 0:
        raise ValueError("source.max_messages 必须为正整数")
    try:
        duration = float(duration) if type(duration) in (float, int, str) else 0.0
    except (ValueError, OverflowError):
        duration = 0.0
    if duration <= 0 or not math.isfinite(duration):
        raise ValueError("source.duration_seconds 必须为有限正数")
    return messages, duration


def stream_event_capacity(remaining: int, max_pages: int) -> int:
    maximum = min(remaining, max_pages)
    if not maximum:
        # Do not publish an empty replacement or trigger removal/notification hooks.
        raise ValueError("流式任务的事件预算为零，未开始采集")
    return maximum
