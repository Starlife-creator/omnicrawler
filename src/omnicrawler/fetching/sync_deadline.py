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
from dataclasses import dataclass
from typing import Any, cast

from ..security.egress import _RuntimeExpiredError


@dataclass(frozen=True, slots=True)
class ReadDeadline:
    end: float
    idle_timeout: float

    def remaining(self) -> float:
        seconds = self.end - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("HTTP 读取超过网络预算截止时间")
        return min(seconds, self.idle_timeout)


_active: ContextVar[ReadDeadline | None] = ContextVar("synchronous_http_deadline", default=None)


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
        if active is not None and isinstance(cause, TimeoutError) and time.monotonic() >= active.end:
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
    def __init__(self, sock: socket.socket, deadline: ReadDeadline) -> None:
        self._sock = sock
        self._raw = sock.makefile("rb", buffering=0)
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        # SocketIO performs one recv and owns a socket reference even after
        # urllib closes the connection object while transferring the response.
        self._sock.settimeout(self._deadline.remaining())
        return self._raw.readinto(buffer)

    def fileno(self) -> int:
        return self._raw.fileno()

    def close(self) -> None:
        if not self.closed:
            try:
                self._raw.close()
            finally:
                super().close()


class _DeadlineSocketFile:
    def __init__(self, sock: socket.socket, deadline: ReadDeadline) -> None:
        self.sock = sock
        self.deadline = deadline

    def makefile(self, mode: str) -> io.BufferedReader:
        if mode != "rb":
            raise ValueError("HTTP response requires a binary reader")
        return io.BufferedReader(_DeadlineRaw(self.sock, self.deadline))


class DeadlineHTTPResponse(http.client.HTTPResponse):
    """Response framing is stdlib-owned; only the underlying recv is bounded."""

    def __init__(self, sock: Any, *args: Any, **kwargs: Any) -> None:
        deadline = _active.get()
        source = sock if deadline is None else _DeadlineSocketFile(sock, deadline)
        # CPython's constructor only calls makefile; its stub requires socket.
        super().__init__(cast(socket.socket, source), *args, **kwargs)

    def begin(self) -> None:
        super().begin()
        # This also runs for a late legitimate 304 before urllib's status handler.
        check_read_deadline()
