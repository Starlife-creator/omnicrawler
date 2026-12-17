"""Absolute synchronous HTTP read-attempt deadlines, local to one caller.

Keep urllib/http.client framing and the pinned socket's own reference count.
A socket inactivity timeout on BufferedReader is not an absolute deadline:
one buffered read may internally call recv many times.
"""
from __future__ import annotations

import http.client
import io
import socket
import time
import urllib.error
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, cast

from ..core.errors import _RuntimeExpiredError


# Fetch checkpoints persist this exception's class name as error_type.
class SourceReadWindowExpired(RuntimeError):  # noqa: N818
    """The selected observation window expired during the pinned HTTP read."""


@dataclass(frozen=True, slots=True)
class ReadDeadline:
    end: float
    idle_timeout: float
    source_window: bool = False

    def remaining(self) -> float:
        seconds = self.end - time.monotonic()
        if seconds <= 0:
            if self.source_window:
                raise SourceReadWindowExpired()
            raise TimeoutError("HTTP 读取超过网络预算截止时间")
        return min(seconds, self.idle_timeout)


_active: ContextVar[ReadDeadline | None] = ContextVar("synchronous_http_deadline", default=None)


class NativeResponseOctetLimitExceeded(RuntimeError):  # noqa: N818
    """A bounded HTTP parser needs input beyond its plaintext response-stream cap."""


@dataclass(slots=True)
class NativeResponseOctetCap:
    """Independent synchronous receive cap, not a task-body or physical-wire ledger.

    Counts plaintext delivered by SocketIO (including HTTP framing). It does
    not count TLS records, kernel arrivals or bytes delivered by other engines.
    A caller may retain one cap across its sequential responses.
    """

    maximum: int
    _consumed: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        if type(self.maximum) is not int or self.maximum <= 0:
            raise ValueError("the native response octet cap must be a positive integer")

    @property
    def consumed(self) -> int:
        return self._consumed

    def bound_read(self, buffer: memoryview) -> memoryview:
        if not buffer:
            return buffer
        remaining = self.maximum - self._consumed
        if remaining <= 0:
            # An artificial EOF could accept a truncated header, chunk, or body.
            raise NativeResponseOctetLimitExceeded("原生 HTTP 响应流明文字节额度已用尽")
        return buffer[:remaining]

    def _settle(self, received: int | None) -> None:
        if received is not None:
            self._consumed += received


_response_cap: ContextVar[NativeResponseOctetCap | None] = ContextVar(
    "synchronous_http_response_octet_cap", default=None,
)


@contextmanager
def use_native_response_octet_cap(cap: NativeResponseOctetCap) -> Iterator[None]:
    """Set an internal candidate scope before any response parsing."""
    token = _response_cap.set(cap)
    try:
        yield
    finally:
        _response_cap.reset(token)


@contextmanager
def use_read_deadline(deadline: ReadDeadline | None) -> Iterator[None]:
    token = _active.set(deadline)
    try:
        yield
    finally:
        _active.reset(token)


def check_read_deadline() -> None:
    active = _active.get()
    if active is not None:
        active.remaining()


@contextmanager
def classify_deadline() -> Iterator[None]:
    """Convert a late read to broker runtime quota failure before releasing its slot."""
    try:
        yield
    except (TimeoutError, urllib.error.URLError) as error:
        active = _active.get()
        cause = error.reason if isinstance(error, urllib.error.URLError) else error
        if (active is not None and not active.source_window
                and isinstance(cause, TimeoutError) and time.monotonic() >= active.end):
            raise _RuntimeExpiredError() from None
        raise


def connection_timeout(existing: Any) -> Any:
    deadline = _active.get()
    return existing if deadline is None else deadline.remaining()


def refresh_socket_timeout(sock: socket.socket | None) -> None:
    deadline = _active.get()
    if deadline is not None and sock is not None:
        sock.settimeout(deadline.remaining())


class _DeadlineRaw(io.RawIOBase):
    def __init__(
        self, sock: socket.socket, deadline: ReadDeadline | None,
        cap: NativeResponseOctetCap | None = None,
    ) -> None:
        self._sock = sock
        self._raw = sock.makefile("rb", buffering=0)
        self._deadline = deadline
        self._cap = cap

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        # SocketIO performs one recv and owns a socket reference even after
        # urllib closes the connection object while transferring the response.
        deadline = self._deadline
        timeout = deadline.remaining() if deadline is not None else None
        cap = self._cap
        if cap is not None:
            buffer = cap.bound_read(memoryview(buffer).cast("B"))
            if not buffer:
                return 0  # No raw receive at all for an empty destination.
        if timeout is not None:
            self._sock.settimeout(timeout)
        try:
            received = self._raw.readinto(buffer)
        except TimeoutError:
            # Classify the timeout according to the limit actually applied to
            # this recv, before grant settlement or response cleanup can wait.
            if (deadline is not None and timeout is not None and deadline.source_window
                    and timeout < deadline.idle_timeout and time.monotonic() >= deadline.end):
                raise SourceReadWindowExpired() from None
            raise
        if cap is not None:
            cap._settle(received)
        return received

    def fileno(self) -> int:
        return self._raw.fileno()

    def close(self) -> None:
        if not self.closed:
            try:
                self._raw.close()
            finally:
                super().close()


class _DeadlineSocketFile:
    def __init__(
        self, sock: socket.socket, deadline: ReadDeadline | None,
        cap: NativeResponseOctetCap | None = None,
    ) -> None:
        self.sock = sock
        self.deadline = deadline
        self.cap = cap

    def makefile(self, mode: str) -> io.BufferedReader:
        if mode != "rb":
            raise ValueError("HTTP response requires a binary reader")
        return io.BufferedReader(_DeadlineRaw(self.sock, self.deadline, self.cap))


class DeadlineHTTPResponse(http.client.HTTPResponse):
    """Response framing is stdlib-owned; only the underlying recv is bounded."""

    def __init__(self, sock: Any, *args: Any, **kwargs: Any) -> None:
        deadline = _active.get()
        cap = _response_cap.get()
        source = sock if deadline is None and cap is None else _DeadlineSocketFile(sock, deadline, cap)
        # CPython's constructor only calls makefile; its stub requires socket.
        super().__init__(cast(socket.socket, source), *args, **kwargs)

    def begin(self) -> None:
        super().begin()
        # This also runs for a late legitimate 304 before urllib's status handler.
        check_read_deadline()
