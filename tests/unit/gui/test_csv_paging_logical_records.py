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
