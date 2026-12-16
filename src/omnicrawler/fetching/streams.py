from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from ..core.config import AppConfig
from ..core.errors import ResponseTooLargeError
from ..core.models import CrawlRequest, ExtractedRecord
from ..core.safe_data import safe_float, safe_int, safe_json_loads
from ..core.utils import human_bytes
from ..security.egress import EgressBroker
from .http_client import build_safe_opener
from .sync_deadline import (
    ReadDeadline,
    SourceReadWindowExpired,
    check_read_deadline,
    classify_deadline,
    use_read_deadline,
)

LOGGER = logging.getLogger(__name__)


def collect_sse(
    config: AppConfig,
    request: CrawlRequest,
    should_continue: Callable[[], bool] | None = None,
    egress: EgressBroker | None = None,
    max_messages: int | None = None,
    *,
    source_deadline: float | None = None,
) -> list[ExtractedRecord]:
    source = config.section("source")
    maximum = max_messages if max_messages is not None else (safe_int(source.get("max_messages"), default=100) or 100)
    timeout = safe_float(source.get("duration_seconds"), default=60.0) or 60.0
    maximum_bytes = safe_int(config.section("http").get("max_response_bytes"), default=50_000_000) or 50_000_000
    headers = {
        "Accept": "text/event-stream", "User-Agent": config.section("http").get("user_agent", "OmniCrawler"),
        **config.section("http").get("headers", {}), **source.get("headers", {}), **request.headers,
    }
    import urllib.request

    broker = egress or EgressBroker(config)
    raw = urllib.request.Request(request.url, headers=headers)
    records: list[ExtractedRecord] = []
    window_end = time.monotonic() + timeout if source_deadline is None else source_deadline
    consumed = 0
    opener = build_safe_opener(config, target_policy=broker.policy, include_cookies=False, egress=broker)
    read_only = request.method.upper() == "GET" and request.body is None
    idle_timeout = float(config.section("http").get("timeout_seconds", 25))
    end = broker.runtime_deadline if read_only else None
    # Only the explicitly declared pipeline observation window is a new
    # transport bound; direct calls and omitted defaults keep existing behavior.
    source_first = (read_only and source_deadline is not None and "duration_seconds" in source
                    and idle_timeout > 0 and (end is None or window_end < end))
    transport_end = window_end if source_first else end
    deadline = (ReadDeadline(transport_end, idle_timeout, source_window=source_first)
                if transport_end is not None else None)
    try:
        with broker.request(
            request.url, purpose="stream", headers=headers, read_only=read_only,
        ), use_read_deadline(deadline), classify_deadline():
            check_read_deadline()
            with opener.open(raw, timeout=idle_timeout) as response:
                event: dict[str, list[str]] = {}
                eof_streak = 0
                while len(records) < maximum and time.monotonic() < window_end:
                    if should_continue is not None and not should_continue():
                        break
                    if broker.maximum_bytes:
                        line_bytes = broker.read_body(response, maximum_bytes - consumed, url=request.url, line=True)
                    else:
                        try:
                            line_bytes = response.readline()
                        except TimeoutError:
                            # The uncapped reader has no reservation to settle.
                            # Account for completed lines, not an unknown partial one.
                            if consumed and not source_first and end is not None and time.monotonic() >= end:
                                broker.record_response(consumed, url=request.url)
                            raise
                    # A line that arrives after the source window is still
                    # received bytes, but cannot complete a business event.
                    in_window = time.monotonic() < window_end
                    consumed += len(line_bytes)
                    if consumed > maximum_bytes:
                        raise ResponseTooLargeError(f"SSE数据超过大小限制: > {human_bytes(maximum_bytes)}")
                    if not in_window:
                        break
                    if not line_bytes:
                        # EOF：服务端断开连接。连续多次空读判定为断开，避免忙循环占 CPU；
                        # 正常 SSE 的事件分隔空行会返回 b"\n"，不会被误判。
                        eof_streak += 1
                        if eof_streak >= 3:
                            if event:
                                data = {key: "\n".join(values) for key, values in event.items()}
                                records.append(ExtractedRecord(request.url, "sse_event", data))
                                event = {}
                            break
                        continue
                    eof_streak = 0
                    line = line_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        if event:
                            data = {key: "\n".join(values) for key, values in event.items()}
                            records.append(ExtractedRecord(request.url, "sse_event", data))
                            event = {}
                        continue
                    if line.startswith(":") or ":" not in line:
                        continue
                    key, value = line.split(":", 1)
                    event.setdefault(key, []).append(value.lstrip())
            if not broker.maximum_bytes:
                broker.record_response(consumed, url=request.url)
    except SourceReadWindowExpired:
        # Leave the broker context as an interrupted read, not a late
        # successful egress result. A capped in-flight line already kept its
        # grant; uncapped reads know only the length of completed lines.
        if not broker.maximum_bytes and consumed:
            broker.record_response(consumed, url=request.url)
    return records


async def _websocket_collect(
    config: AppConfig,
    request: CrawlRequest,
    should_continue: Callable[[], bool] | None = None,
    egress: EgressBroker | None = None,
    max_messages: int | None = None,
) -> list[ExtractedRecord]:
    from collections.abc import AsyncIterator
    from contextlib import AsyncExitStack, asynccontextmanager

    from ..security.egress import _RuntimeExpiredError

    try:
        import websockets
    except ImportError as exc:
        raise RuntimeError("缺少websockets，请安装 omnicrawler[streams]") from exc
    source = config.section("source")
    maximum = max_messages if max_messages is not None else (safe_int(source.get("max_messages"), default=100) or 100)
    duration = safe_float(source.get("duration_seconds"), default=60.0) or 60.0
    records: list[ExtractedRecord] = []
    started = time.monotonic()
    consumed = 0
    maximum_bytes = safe_int(config.section("http").get("max_response_bytes"), default=50_000_000) or 50_000_000
    headers = {**config.section("http").get("headers", {}), **source.get("headers", {}), **request.headers}
    broker = egress or EgressBroker(config)
    # B03-004：websockets 尊重 verify_tls（默认开启校验），与 HTTP 路径行为一致。
    verify_tls = bool(config.section("http").get("verify_tls", True))
    ssl_context = None
    if request.url.startswith(("wss://", "wss:")):
        import ssl

        ssl_context = ssl.create_default_context()
        if not verify_tls:
            ssl_context.check_hostname = False
            ssl_context.verify_mode = ssl.CERT_NONE
            LOGGER.warning("WebSocket 路径 verify_tls=false：TLS 校验已关闭（仅限受控内网站点）")
    subscribe = source.get("subscribe")
    eligible = request.method.upper() == "GET" and request.body is None
    receive_end = broker.runtime_deadline if eligible else None
    opening_end = receive_end if subscribe is None else None
    open_timeout = max(0.1, min(30.0, safe_float(source.get("open_timeout_seconds"), default=30.0) or 30.0))
    # A broker deadline limits read-only opening and delivery of messages;
    # protocol teardown has its own short, bounded allowance when opted in.
    close_options: dict[str, Any] = {"close_timeout": 0.25} if opening_end is not None else {}

    def task_time_left(deadline: float | None) -> float | None:
        if deadline is None:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _RuntimeExpiredError()
        return remaining

    @asynccontextmanager
    async def within_task_time(deadline: float | None) -> AsyncIterator[None]:
        timer = asyncio.timeout(task_time_left(deadline))
        try:
            async with timer:
                yield
        except TimeoutError as exc:
            if timer.expired():
                raise _RuntimeExpiredError() from exc
            raise

    # A completed subscription send may have side effects. Bound later
    # receives without classifying this attempt as a resumable read.
    with broker.request(request.url, purpose="stream", headers=headers, read_only=opening_end is not None):
        try:
            async with AsyncExitStack() as resources:
                # Opening and each receive use the same absolute egress time.
                # The library's own opening timeout and the source receive
                # window remain distinct and can still expire first.
                async with within_task_time(opening_end):
                    socket = await resources.enter_async_context(websockets.connect(
                        request.url, additional_headers=headers or None, ssl=ssl_context,
                        open_timeout=open_timeout, **close_options,
                    ))
                task_time_left(opening_end)
                if subscribe is not None:
                    # Opening is unchanged, but an expired cap cannot start
                    # an outbound subscription with possible side effects.
                    task_time_left(receive_end)
                    await socket.send(json.dumps(subscribe, ensure_ascii=False) if isinstance(subscribe, (dict, list)) else str(subscribe))
                while len(records) < maximum and time.monotonic() - started < duration:
                    task_time_left(receive_end)
                    if should_continue is not None and not should_continue():
                        break
                    remaining = max(0.1, duration - (time.monotonic() - started))
                    try:
                        async with within_task_time(receive_end):
                            message = await asyncio.wait_for(socket.recv(), timeout=remaining)
                    except TimeoutError:
                        break
                    consumed += len(message) if isinstance(message, bytes) else len(message.encode("utf-8"))
                    task_time_left(receive_end)  # Do not accept a frame returned at the deadline.
                    if consumed > maximum_bytes:
                        raise ResponseTooLargeError(f"WebSocket数据超过大小限制: > {human_bytes(maximum_bytes)}")
                    if isinstance(message, bytes):
                        data: Any = {"binary_hex": message.hex(), "size": len(message)}
                    else:
                        parsed = safe_json_loads(message)
                        data = parsed if parsed is not None else {"text": message}
                    records.append(ExtractedRecord(request.url, "websocket_message", data if isinstance(data, dict) else {"value": data}))
        except _RuntimeExpiredError:
            # Decoded, completed messages already handed to this collector
            # are not free, even when all staged records are rejected. If
            # settlement itself hits the byte cap, retain that existing
            # refusal rather than claiming a debit that did not commit.
            if consumed:
                broker.record_response(consumed, url=request.url)
            raise
        broker.record_response(consumed, url=request.url)
    return records


def collect_websocket(
    config: AppConfig,
    request: CrawlRequest,
    should_continue: Callable[[], bool] | None = None,
    egress: EgressBroker | None = None,
    max_messages: int | None = None,
) -> list[ExtractedRecord]:
    return asyncio.run(_websocket_collect(config, request, should_continue, egress, max_messages))
