"""Excel (.xlsx) 流式只读/只写后端（可选依赖 openpyxl，含公式注入防护）。"""

from __future__ import annotations

from collections.abc import Generator, Iterable, Iterator
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any, BinaryIO

from omnicrawler.core.utils import excel_integer_needs_text, excel_safe

from ._common import (
    LOGGER,
    READERS,
    WRITERS,
    CanonicalRecords,
    ReaderFn,
    WriterFn,
    _ensure_parent_dir,
    _ordered_columns,
    _ProgressEmitter,
    _record_rejection,
    _require_file,
    _require_unique_header,
    atomic_output,
    check_cancel,
    register_reader,
    register_writer,
)

# ── XLSX ─────────────────────────────────────────────────
XLSX_ROW_LIMIT = 1_000_000


def _formula_cache_rows(
    stream: BinaryIO, options: dict[str, Any],
) -> Generator[tuple[int, list[int], list[int]], None, None]:
    """Inspect only formula/cache markers, one physical worksheet row at a time.

    openpyxl's data-only parser intentionally loses the distinction between an
    ordinary blank, an empty cached string and a formula with no saved result.
    Reuse its XML parser/settings. No second workbook, sharedStrings table,
    formula evaluation or external link resolution is needed.
    """
    from openpyxl.utils.cell import coordinate_to_tuple
    from openpyxl.xml.constants import SHEET_MAIN_NS
    from openpyxl.xml.functions import iterparse

    ns = "{" + SHEET_MAIN_NS + "}"
    data_tag, row_tag, cell_tag, formula_tag, value_tag, inline_tag = (
        ns + tag for tag in ("sheetData", "row", "c", "f", "v", "is")
    )
    sheet_data = None
    row_index = 0
    for event, element in iterparse(stream, events=("start", "end")):
        if event == "start":
            if element.tag == data_tag:
                sheet_data = element
            continue
        if element is sheet_data:
            break
        if sheet_data is None or element.tag != row_tag:
            continue
        check_cancel(options)
        row_ref = element.get("r")
        if row_ref is None:
            row_index += 1
        else:
            try:
                row_index = int(row_ref)
            except ValueError:
                # Match openpyxl's tolerance for an integral decimal row reference.
                number = float(row_ref)
                if not number.is_integer():
                    raise ValueError(f"Invalid XLSX worksheet row number: {row_ref}") from None
                row_index = int(number)
        missing = []
        empty_strings = []
        anchor = None
        offset = 0
        for cell in element.iterfind(cell_tag):
            ref = cell.get("r")
            if ref:
                anchor, offset = ref, 0
            else:
                offset += 1
            if cell.find(formula_tag) is None:
                continue
            value = cell.find(value_tag)
            if value is not None and value.text not in (None, ""):
                continue  # "0", boolean false, error values, etc. are real saved results.
            column = (coordinate_to_tuple(anchor)[1] if anchor else 0) + offset
            if cell.get("t") == "str" and value is not None:
                empty_strings.append(column)
            elif cell.get("t") == "inlineStr" and cell.find(inline_tag) is not None:
                continue  # openpyxl reads the explicit inline string directly.
            else:
                missing.append(column)
        element.clear()
        sheet_data.remove(element)  # do not retain one empty XML node per row.
        yield row_index, missing, empty_strings


def _iter_xlsx(path: Path, options: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield worksheet records without silently treating a missing formula cache as a blank."""
    from openpyxl import load_workbook
    from openpyxl.utils.cell import get_column_letter

    _require_file(path)
    check_cancel(options)
    stats = options.get("_read_stats")
    if stats is not None:
        stats["complete"] = False
        stats.setdefault("rejected_records", 0)
        stats.setdefault("rejection_samples", [])
    sheet_name = options.get("sheet")
    data_only = bool(options.get("data_only", True))
    on_error = str(options.get("on_error", "skip")).lower()
    pe = _ProgressEmitter(options.get("on_line_progress"))
    accepted = 0
    row_num = 0
    missing_cells = 0
    missing_samples: list[str] = []
    with ExitStack() as resources:
        stream = resources.enter_context(path.open("rb"))
        workbook = resources.enter_context(closing(load_workbook(
            stream, read_only=True, data_only=data_only, keep_links=False,
        )))
        sheet = workbook[sheet_name] if sheet_name else workbook.active
        # The read-only sheet owns the resolved workbook relationship (not a
        # guessed sheet1.xml). Open only that part on the workbook's existing ZIP.
        cache_rows = None
        if data_only:
            xml = resources.enter_context(sheet._get_source())
            cache_rows = resources.enter_context(closing(_formula_cache_rows(xml, options)))
            if stats is not None:
                stats["xlsx_missing_formula_cache_cells"] = 0
                stats["xlsx_missing_formula_cache_samples"] = missing_samples
        metadata = next(cache_rows, None) if cache_rows is not None else None
        rows_iter = sheet.iter_rows(values_only=True)
        if close := getattr(rows_iter, "close", None):
            resources.callback(close)
        header: list[str] = []
        for row_num, row in enumerate(rows_iter, start=1):
            check_cancel(options)
            explicit_empty: list[int] = []
            if metadata is not None and metadata[0] == row_num:
                _, missing, explicit_empty = metadata
                metadata = next(cache_rows, None) if cache_rows is not None else None
                if missing:
                    missing_cells += len(missing)
                    sample = [f"{sheet.title}!{get_column_letter(col)}{row_num}" for col in missing[:10]]
                    missing_samples.extend(sample[:10 - len(missing_samples)])
                    if stats is not None:
                        stats["xlsx_missing_formula_cache_cells"] = missing_cells
                    reason = (
                        f"XLSX 第 {row_num} 行有 {len(missing)} 个公式缺少缓存结果（{', '.join(sample)}）。"
                        "请在可信电子表格软件中重新计算并保存，或在需要公式文本时显式选择 data_only=False。"
                    )
                    if row_num == 1 or on_error == "abort":
                        raise ValueError(reason)
                    _record_rejection(options, row_num, reason)
                    continue
            if explicit_empty:
                values = list(row)
                for col in explicit_empty:
                    if col <= len(values):
                        values[col - 1] = ""
                row = tuple(values)
            if row_num == 1:
                header = [str(value) if value is not None else f"col_{index}" for index, value in enumerate(row)]
                _require_unique_header(header, format_name="XLSX")
                continue
            if not explicit_empty and all(value is None or value == "" for value in row):
                continue
            if len(row) > len(header):
                header.extend(f"col_{index}" for index in range(len(header), len(row)))
                _require_unique_header(header, format_name="XLSX")
            record = {key: value for key, value in zip(header, row, strict=False)}
            accepted += 1
            yield record
            pe.emit(line_num=row_num, records_so_far=accepted)

    if stats is not None:
        stats["complete"] = True
    if missing_cells:
        LOGGER.warning("XLSX 有 %d 个公式缺少缓存结果；已跳过受影响的行。请重新计算并保存。示例：%s",
                       missing_cells, ", ".join(missing_samples))
    pe.flush(line_num=row_num, records_so_far=accepted)


def _write_xlsx_iter(
    rows: Iterable[dict[str, Any]],
    path: Path,
    options: dict[str, Any],
    *,
    columns: list[str],
    total: int,
) -> dict[str, Any]:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill

    _ensure_parent_dir(path)
    pe = _ProgressEmitter(options.get("on_write_progress"))
    wb = Workbook(write_only=True)
    ws = wb.create_sheet()
    ws.title = "结构化记录"
    ws.freeze_panes = "A2"
    # B-P2-18：表头单元格统一经 excel_safe 中和公式注入（数据行已处理，补齐表头面）。
    header = [WriteOnlyCell(ws, value=excel_safe(column)) for column in columns]
    for cell in header:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
    ws.append(header)
    warnings: list[str] = []
    if total > XLSX_ROW_LIMIT:
        warnings.append(
            f"XLSX 超过应用单表上限 {XLSX_ROW_LIMIT} 条，仅写前 {XLSX_ROW_LIMIT} 条，"
            f"省略 {total - XLSX_ROW_LIMIT} 条"
        )
        LOGGER.warning(warnings[-1])
    written = 0
    seen = 0
    truncated_cells = 0
    text_integer_cells = 0
    try:
        with atomic_output(path, options) as tmp:
            for row in rows:
                check_cancel(options)
                seen += 1
                if written >= XLSX_ROW_LIMIT:
                    pe.emit(written=written, total=total)
                    continue
                values = []
                for key in columns:
                    value = row.get(key, "")
                    if excel_integer_needs_text(value):
                        text_integer_cells += 1
                    safe = excel_safe(value, preserve_integer_precision=True)
                    if isinstance(value, str) and (len(value) > 32700 or len(safe) > 32700):
                        truncated_cells += 1
                    if isinstance(safe, str):
                        safe = safe[:32700]
                    values.append(safe)
                ws.append(values)
                written += 1
                pe.emit(written=written, total=total)
            check_cancel(options)
            wb.save(tmp)
            pe.flush(written=written, total=total)
    except (PermissionError, OSError) as exc:
        raise RuntimeError(f"无法写入 Excel 文件 {path}（可能被其他程序占用或目录不可写）: {exc}") from exc
    finally:
        if not ws.closed:
            try:
                ws.close()
            except Exception:  # noqa: BLE001 - cleanup must not mask the conversion error
                LOGGER.warning("无法完整关闭 XLSX 流式工作表", exc_info=True)
        wb.close()
    if truncated_cells:
        warnings.append(f"XLSX 有 {truncated_cells} 个单元格超过应用字符上限，内容已截断")
    if text_integer_cells:
        warnings.append(f"XLSX: preserved {text_integer_cells} long integer cells as text")
    return {
        "rows": written, "columns": columns, "warnings": warnings, "sheet": "结构化记录",
        "omitted_records": seen - written, "truncated_cells": truncated_cells,
    }


def _register_xlsx() -> None:
    try:
        from openpyxl import Workbook  # noqa: F401
    except ImportError:
        return

    @register_reader(".xlsx")
    def read_xlsx(path: Path, options: dict[str, Any]) -> CanonicalRecords:
        return list(_iter_xlsx(path, options))

    @register_writer(".xlsx")
    def write_xlsx(rows: CanonicalRecords, path: Path, options: dict[str, Any]) -> dict[str, Any]:
        # 文档工作表的写出（`_document_ir`）属插件职责，宿主侧不处理：
        # 表格读写只管"记录 → xlsx"，文档格式由以插件内部的 convertx 处理。
        columns = _ordered_columns(rows, prefer=options.get("columns") or [])
        return _write_xlsx_iter(rows, path, options, columns=columns, total=len(rows))


_register_xlsx()
_BUILTIN_XLSX_READER: ReaderFn | None = READERS.get(".xlsx")
_BUILTIN_XLSX_WRITER: WriterFn | None = WRITERS.get(".xlsx")


