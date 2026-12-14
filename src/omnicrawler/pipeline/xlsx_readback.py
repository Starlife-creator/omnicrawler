"""Read back the main sheet of our staged write-only XLSX, not arbitrary input workbooks."""
from __future__ import annotations

import math
import stat
import warnings
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import closing
from pathlib import Path
from typing import Any, BinaryIO

from ..core.utils import excel_safe
from .delivery_cutoff import DeliveryStoppedError
from .record_readback import ReadbackSurface, RecordLabel, expected_table_rows

_SHEET = "结构化记录"


class _CellOverrideError(Exception):
    """Sheet metadata would change values after normal workbook loading."""


def _rows(stream: BinaryIO, ns: str) -> Iterator[Any]:
    # iter_rows can silently hide duplicate rows and cells, or stop at a stale
    # worksheet dimension. Inspect the actual row stream in the resolved sheet.
    from openpyxl.xml.functions import iterparse

    data_tag, row_tag = ns + "sheetData", ns + "row"
    # Neither is emitted by the writer. Both can silently replace a value
    # (including a blank) after the physical sheet data has been read.
    overrides = {ns + "mergeCells", ns + "hyperlinks"}
    data = None
    seen = False
    for event, element in iterparse(stream, events=("start", "end")):
        if event == "start":
            if element.tag in overrides:
                raise _CellOverrideError
            if element.tag == data_tag:
                if seen:
                    raise ValueError("duplicate worksheet data")
                data, seen = element, True
        elif element.tag == row_tag:
            if data is None:
                raise ValueError("row outside worksheet data")
            yield element
            element.clear()
            data.remove(element)
        elif element is data:
            data = None


def _matches(cell: Any, value: Any, ns: str) -> bool:
    # The built-in writer uses inline strings, including an explicit empty
    # cell for null/absent fields. Never compare the cached result of a formula.
    kind = cell.get("t", "n")
    if kind == "inlineStr" and isinstance(value, str):
        if not len(cell):
            return value == ""
        return (len(cell) == 1 and cell[0].tag == ns + "is" and len(cell[0]) == 1
                and cell[0][0].tag == ns + "t" and not len(cell[0][0])
                and (cell[0][0].text or "") == value)
    if len(cell) != 1 or cell[0].tag != ns + "v" or len(cell[0]):
        return False
    text = cell[0].text
    if kind == "b":
        return type(value) is bool and text == ("1" if value else "0")
    if kind == "n":
        # Match openpyxl's 16 significant digits, not a tolerance that would
        # accept a different number. Booleans and long integer text stay distinct.
        return type(value) in (int, float) and math.isfinite(value) and text == format(value, ".16g")
    if kind == "e":
        from openpyxl.cell.cell import ERROR_CODES

        return value in ERROR_CODES and value == text
    return False


def _open(stream: BinaryIO) -> Any:
    from openpyxl import load_workbook

    # An invalid defined name can echo its original contents in a warning.
    # Limit the filter to this reader while it is loading workbook metadata.
    with warnings.catch_warnings():
        warnings.filterwarnings("error", category=UserWarning, module=r"^openpyxl(?:\.|$)")
        return load_workbook(stream, read_only=True, data_only=False, keep_links=False)


def verify_records_xlsx(path: Path, labels: list[RecordLabel], data_rows: list[Any], declared: Any,
                        check: Callable[[], None] | None = None) -> None:
    """Check physical order, type and value without reopening state or evaluating formulas."""
    position = 1
    try:
        from openpyxl.utils.cell import get_column_letter
        from openpyxl.xml.constants import SHEET_MAIN_NS

        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("not a regular file")
        ns = "{" + SHEET_MAIN_NS + "}"
        expected = expected_table_rows(labels, data_rows, declared, check)
        with path.open("rb") as stream, closing(_open(stream)) as book:
            if book.sheetnames.count(_SHEET) != 1 or book.sheetnames[0] != _SHEET:
                raise ValueError("missing or misplaced records sheet")
            # A numeric value with a date style is read as a date. Our writer
            # styles only the header and emits General format for all cells.
            header_styles = {str(i) for i, style in enumerate(book._cell_styles) if style.numFmtId == 0}
            if "0" not in header_styles:
                raise ValueError("incorrect default cell format")
            sheet = book[_SHEET]
            if (sheet.sheet_state != "visible" or sheet.min_row != 1 or sheet.min_column != 1
                    or sheet.max_row not in (None, len(labels) + 1)):
                raise ValueError("incorrect sheet range")
            # Same resolved read-only source as the table I/O formula reader.
            with sheet._get_source() as source:
                columns: list[str] = []
                for values, row in zip(expected, _rows(source, ns), strict=True):
                    if position == 1:
                        columns = [get_column_letter(i + 1) for i in range(len(values))]
                        if sheet.max_column not in (None, len(columns)):
                            raise ValueError("incorrect sheet width")
                    if row.get("r") != str(position) or len(row) != len(columns):
                        raise ValueError("incorrect row")
                    styles = header_styles if position == 1 else {"0"}
                    for column, cell, value in zip(columns, row, values, strict=True):
                        if position > 1:
                            value = excel_safe(value, preserve_integer_precision=True)
                        if (cell.tag != ns + "c" or cell.get("r") != f"{column}{position}"
                                or cell.get("s", "0") not in styles or not _matches(cell, value, ns)):
                            raise ValueError("incorrect cell")
                    position += 1
        if check is not None:
            check()
    except (DeliveryStoppedError, CancelledError):
        raise
    except _CellOverrideError:
        raise ReadbackSurface.XLSX.rejection("extraction_results.xlsx 结构化记录含合并单元格或超链接，交付复核失败，未发布本次结果") from None
    except Exception:
        # ZIP/XML readers can include raw input or filenames in their exceptions.
        raise ReadbackSurface.XLSX.rejection(f"extraction_results.xlsx 结构化记录第 {position} 行（含表头）交付复核失败，未发布本次结果") from None
