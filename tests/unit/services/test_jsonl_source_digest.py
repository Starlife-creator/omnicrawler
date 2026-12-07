"""Row rejection must not exclude the original bytes from a two-pass source check."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import pytest

from omnicrawler.services.table_io import _iter_jsonl_with_digest, read_jsonl


def test_digest_includes_rejected_bytes_and_original_line_endings(tmp_path: Path) -> None:
    source = tmp_path / "source.jsonl"
    raw = b'{"seq":1}\r{"seq":"\xff"}\r\n\n{"seq":2}'
    source.write_bytes(raw)
    first = sha256()
    expected_rows = [{"seq": 1}, {"seq": 2}]
    assert read_jsonl(source, {"_content_hasher": first}) == expected_rows
    assert first.digest() == sha256(raw).digest()

    def replay():
        second = sha256()
        return list(_iter_jsonl_with_digest(source, {"_content_hasher": second}, second, first.digest()))

    assert replay() == expected_rows
    # Accepted data is identical, but a single changed rejected byte is still a different source.
    source.write_bytes(raw.replace(b"\xff", b"\xfe"))
    with pytest.raises(RuntimeError, match="源文件在转换期间发生变化"):
        replay()
