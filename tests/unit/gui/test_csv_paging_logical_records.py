import csv
import io

import pytest

from omnicrawler.gui.core.csv_page_index import index_csv_pages


def test_csv_page_offsets_start_at_quoted_logical_records(tmp_path):
    path = tmp_path / "records.csv"
    expected = [[str(i), 'comma, "quoted"\r\nsecond line' if i == 1000 else f"value {i}"]
                for i in range(1, 1003)]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "description"])
        writer.writerows(expected)

    headers, count, offsets = index_csv_pages(path, rows_per_page=1000)
    assert headers == ["id", "description"]
    assert count == 1002
    assert len(offsets) == 2

    output = []
    for offset, take in zip(offsets, (1000, 2), strict=True):
        with path.open("rb") as raw:
            raw.seek(offset)
            with io.TextIOWrapper(raw, encoding="utf-8", newline="") as f:
                reader = csv.reader(f)
                output.extend(next(reader) for _ in range(take))
    assert output == expected


def test_cr_and_mixed_newlines_keep_exact_offsets_for_preview_and_full_index(tmp_path):
    path = tmp_path / "mixed.csv"
    header = '\ufeff"id","descr\ription"\r'.encode()
    first = '1,"雪\rsecond line"\r'.encode()
    second = b'2,"next\r\nline",\xff\n'
    last = b"3,fin"
    path.write_bytes(header + first + second + last)

    headers, count, preview = index_csv_pages(path, rows_per_page=1, max_rows=1)
    assert (headers, count, preview) == (["id", "descr\ription"], 1, [len(header)])
    _, count, offsets = index_csv_pages(path, rows_per_page=1)
    assert count == 3
    assert offsets == [len(header), len(header + first), len(header + first + second)]
    with path.open("rb") as raw:
        raw.seek(offsets[1])
        with io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="") as text:
            assert next(csv.reader(text)) == ["2", "next\r\nline", "\ufffd"]


def test_first_page_is_published_before_even_parsing_the_next_record(tmp_path):
    path = tmp_path / "bad-tail.csv"
    # This tail cannot be parsed; a preview collected AFTER a full scan never arrives.
    path.write_bytes(
        '\ufeff"A","B"\r" 雪 ","one\r\ntwo"\r\n'.encode()
        + b'\xff,"x,""y"""\n'
        + b"x" * (csv.field_size_limit() + 1)
    )
    pages = []
    with pytest.raises(csv.Error):
        index_csv_pages(path, rows_per_page=2, on_first_page=lambda h, r: pages.append((h, r)))
    assert pages == [(["A", "B"], [[" 雪 ", "one\r\ntwo"], ["\ufffd", 'x,"y"']])]


@pytest.mark.parametrize("body", [b"", b"x\r", b"x\r1", b"x\r1\r2", b"x\r1\r2\r3"])
def test_first_page_delivered_once_at_page_boundary_or_eof(tmp_path, body):
    path = tmp_path / "short.csv"
    path.write_bytes(body)
    pages = []
    headers, count, _ = index_csv_pages(path, rows_per_page=2, on_first_page=lambda h, r: pages.append((h, r)))
    expected = list(csv.reader(io.StringIO(body.decode(), newline="")))
    assert count == max(0, len(expected) - 1)
    assert pages == [(headers, expected[1:3])]
    assert headers == (expected[0] if expected else [])


@pytest.mark.parametrize("page_size", [0, -1])
def test_preview_cannot_be_unbounded_by_invalid_page_size(tmp_path, page_size):
    with pytest.raises(ValueError, match="rows_per_page"):
        index_csv_pages(tmp_path / "unused", rows_per_page=page_size)
