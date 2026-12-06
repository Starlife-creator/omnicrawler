"""Table I/O retains the same cancellation contract as the lightweight helper."""
import csv

import pytest

from omnicrawler.services import atomic_output as shared
from omnicrawler.services import table_io


def test_table_io_aliases_and_csv_staged_cancellation(tmp_path):
    assert table_io.ConversionCancelledError is shared.ConversionCancelledError
    assert table_io.atomic_output is shared.atomic_output
    assert table_io.check_cancel is shared.check_cancel
    path = tmp_path / "result.csv"
    path.write_bytes(b"previous")
    cancelled = False

    def stop_after_writing(_progress):
        nonlocal cancelled
        cancelled = True

    options = {"_should_stop": lambda: cancelled, "on_write_progress": stop_after_writing}
    with pytest.raises(table_io.ConversionCancelledError):
        table_io.write_csv([{"title": "new"}], path, options)
    assert path.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [path]
    assert table_io.write_csv([{"title": "new"}], path, {})["rows"] == 1
    with path.open(encoding="utf-8-sig", newline="") as stream:
        assert [row["title"] for row in csv.DictReader(stream)] == ["new"]
