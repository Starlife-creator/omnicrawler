"""Owned AF_UNIX stream accounting: no hosts, listeners, kernel counters or TLS."""
from __future__ import annotations

import socket
import time
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from omnicrawler.core.config import AppConfig
from omnicrawler.fetching.sync_deadline import (
    DeadlineHTTPResponse,
    NativeResponseOctetCap,
    NativeResponseOctetLimitExceeded,
    ReadDeadline,
    SourceReadWindowExpired,
    use_native_response_octet_cap,
    use_read_deadline,
)
from omnicrawler.security.egress import EgressBroker

_HEADER = b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
_FIXED_HEADER = _HEADER + b"Content-Length: 3\r\n\r\n"
_CHUNKED = _HEADER + b"Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\nX-Local: fixture\r\n\r\n"
_CLOSE_DELIMITED = _HEADER + b"\r\nabc"


@contextmanager
def _response(
    packet: bytes, *, leave_peer_writable: bool = False,
) -> Iterator[tuple[DeadlineHTTPResponse, list[tuple[int, int | None]], socket.socket]]:
    reads: list[tuple[int, int | None]] = []
    actual_recv = socket.SocketIO.readinto

    def observe(reader: socket.SocketIO, buffer: memoryview) -> int | None:
        received = actual_recv(reader, buffer)
        reads.append((len(buffer), received))
        return received

    client, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with client, peer:
        client.settimeout(2)
        peer.settimeout(2)
        peer.sendall(packet)
        if not leave_peer_writable:
            peer.shutdown(socket.SHUT_WR)
        with patch.object(socket.SocketIO, "readinto", observe):
            response = DeadlineHTTPResponse(client, method="GET")
            try:
                yield response, reads, peer
            finally:
                response.close()


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "requires an owned Unix-domain socket pair")
class NativeResponseOctetCapTests(unittest.TestCase):
    def test_coalesced_sse_line_does_not_receive_beyond_cap_or_double_charge(self) -> None:
        header = _HEADER + b"Content-Type: text/event-stream\r\n\r\n"
        line = b"data: local\n"
        packet = header + line + b"z" * 4096
        root = Path("/tmp/omnicrawler-k12-owned-in-memory")
        broker = EgressBroker(AppConfig(
            root / "unused.yaml", root,
            {"source": {}, "http": {}, "egress": {"maximum_bytes": len(line), "audit": False}}, root,
        ))
        cap = NativeResponseOctetCap(len(header) + len(line))
        with use_native_response_octet_cap(cap), _response(packet) as (response, reads, _peer):
            response.begin()
            self.assertEqual(cap.consumed, len(header) + len(line))
            self.assertEqual(broker.read_body(
                response, len(line), url="http://synthetic.invalid/stream", line=True,
            ), line)
            self.assertEqual(broker.snapshot().response_bytes, len(line))
            with self.assertRaises(NativeResponseOctetLimitExceeded):
                response.readline()
            self.assertEqual(reads, [(cap.maximum, cap.maximum)])

    def test_complete_fixed_and_chunked_frames_can_finish_exactly_at_cap(self) -> None:
        for packet in (_FIXED_HEADER + b"abc", _CHUNKED):
            with self.subTest(packet=packet):
                cap = NativeResponseOctetCap(len(packet))
                with use_native_response_octet_cap(cap), _response(packet) as (response, reads, _peer):
                    response.begin()
                    self.assertEqual(response.read(), b"abc")
                    self.assertEqual(reads, [(len(packet), len(packet))])
                    self.assertEqual(cap.consumed, len(packet))

    def test_short_raw_receive_charges_only_actual_before_next_receive(self) -> None:
        cap = NativeResponseOctetCap(len(_FIXED_HEADER) + 3)
        with use_native_response_octet_cap(cap):
            with _response(_FIXED_HEADER, leave_peer_writable=True) as (response, reads, peer):
                response.begin()
                self.assertEqual(cap.consumed, len(_FIXED_HEADER))
                self.assertEqual(reads, [(cap.maximum, len(_FIXED_HEADER))])
                peer.sendall(b"abc" + b"z" * 20)
                peer.shutdown(socket.SHUT_WR)
                self.assertEqual(response.read(), b"abc")
                self.assertEqual(reads[-1], (3, 3))
                self.assertEqual(cap.consumed, cap.maximum)

    def test_trailer_and_close_delimited_boundary_do_not_fake_eof(self) -> None:
        for packet, limit in ((_CHUNKED, len(_CHUNKED) - 1), (_CLOSE_DELIMITED, len(_CLOSE_DELIMITED))):
            with self.subTest(limit=limit):
                cap = NativeResponseOctetCap(limit)
                with use_native_response_octet_cap(cap), _response(packet) as (response, reads, _peer):
                    response.begin()
                    with self.assertRaises(NativeResponseOctetLimitExceeded):
                        response.read()
                    self.assertEqual(reads, [(limit, limit)])
                    self.assertEqual(cap.consumed, limit)

    def test_limit_before_header_terminator_does_not_accept_header(self) -> None:
        cap = NativeResponseOctetCap(len(_FIXED_HEADER) - 1)
        with use_native_response_octet_cap(cap), _response(_FIXED_HEADER + b"abc") as (response, reads, _peer):
            with self.assertRaises(NativeResponseOctetLimitExceeded):
                response.begin()
            self.assertEqual(reads, [(cap.maximum, cap.maximum)])

    def test_same_cap_across_two_sequential_responses(self) -> None:
        packet = _FIXED_HEADER + b"abc"
        second_read = len(_FIXED_HEADER) - 1
        cap = NativeResponseOctetCap(len(packet) + second_read)
        with use_native_response_octet_cap(cap):
            with _response(packet) as (first, _first_reads, _peer):
                first.begin()
                self.assertEqual(first.read(), b"abc")
            with _response(packet) as (second, second_reads, _peer):
                with self.assertRaises(NativeResponseOctetLimitExceeded):
                    second.begin()
                self.assertEqual(second_reads, [(second_read, second_read)])
        self.assertEqual(cap.consumed, cap.maximum)

    def test_deadline_remains_distinct_at_a_spent_cap(self) -> None:
        packet = _FIXED_HEADER + b"abc"
        cap = NativeResponseOctetCap(len(packet))
        with use_native_response_octet_cap(cap):
            with _response(packet) as (first, _first_reads, _peer):
                first.begin()
                self.assertEqual(first.read(), b"abc")
            with use_read_deadline(ReadDeadline(time.monotonic() - 1, 1, source_window=True)):
                with _response(packet) as (second, reads, _peer):
                    with self.assertRaises(SourceReadWindowExpired):
                        second.begin()
                    self.assertFalse(reads)

    def test_default_scope_never_spends_a_previous_cap(self) -> None:
        packet = _FIXED_HEADER + b"abc"
        cap = NativeResponseOctetCap(1)
        with use_native_response_octet_cap(cap), _response(packet) as (response, _reads, _peer):
            with self.assertRaises(NativeResponseOctetLimitExceeded):
                response.begin()
        with use_read_deadline(ReadDeadline(time.monotonic() + 2, 1)), _response(packet) as (response, _reads, _peer):
            response.begin()
            self.assertEqual(response.read(), b"abc")
        self.assertEqual(cap.consumed, 1)


if __name__ == "__main__":
    unittest.main()
