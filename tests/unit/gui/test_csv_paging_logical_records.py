import csv
import io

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
    last = "3,fin".encode()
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
