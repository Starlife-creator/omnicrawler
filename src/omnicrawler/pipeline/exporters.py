from __future__ import annotations

import csv
import errno
import gc
import json
import logging
import os
import pickle
import re
import shutil
import stat
import tempfile
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import ExitStack, closing
from itertools import chain, islice
from pathlib import Path
from time import sleep
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from ..core.config import AppConfig
from ..core.export_policy import (
    retain_verified_previous_requested,
    verify_artifact_report_requested,
    verify_jsonl_requested,
    verify_records_csv_requested,
    verify_records_parquet_requested,
    verify_records_xlsx_requested,
)
from ..core.file_lock import file_lock
from ..core.safe_data import safe_json_loads
from ..core.utils import excel_safe, utcnow
from ..quality.artifact_integrity import verify_artifacts
from ..quality.error_center import build_error_center
from ..quality.output_metrics import record_quality_counts
from ..quality.quality_report import build_quality_report
from ..quality.schema_registry import ALLOWED_EXPORT_SQL_TYPES, export_types_from_rules
from ..security.paths import require_workspace_path
from ..security.redaction import redact_log_text
from ..state import StateStore
from ..state.state_store import DELIVERY_RESPONSE_COLUMNS
from .delivery_cutoff import DeliveryCutoff
from .export_receipts import validate_default_export_directory
from .record_readback import ReadbackSurface, RecordLabel, verify_records_jsonl
from .submission_budget import submission_receipt

if TYPE_CHECKING:
    from ..quality.delivery_privacy import DeliveryPrivacy

LOGGER = logging.getLogger("omnicrawler")

# Security: validate column names against a strict whitelist before constructing DDL.
# Only standard SQL identifiers (letters, digits, underscores; must start with a
# letter or underscore) are allowed. This prevents SQL injection through
# data-driven column names in the DuckDB export path.
_VALID_COLUMN_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _validate_column_names(columns: list[str]) -> list[str]:
    """Validate that all column names match the safe identifier whitelist.

    Args:
        columns: Column names extracted from data records.

    Returns:
        The validated column names.

    Raises:
        ValueError: If any column name contains characters outside the safe set.
    """
    seen: dict[str, str] = {}
    for name in columns:
        if not isinstance(name, str):
            raise ValueError(f"Invalid DuckDB column name: {name!r}")
        folded = name.lower()
        if folded in seen:
            raise ValueError(f"DuckDB column names collide (case-insensitive): {seen[folded]!r}, {name!r}")
        seen[folded] = name
        if not _VALID_COLUMN_RE.fullmatch(name):
            raise ValueError(
                f"Invalid DuckDB column name: {name!r}. "
                f"Only alphanumeric characters and underscores are allowed "
                f"(must start with a letter or underscore)."
            )
    return columns


def _infer_column_type(
    name: str, records: list[dict[str, Any]], declared: str | None = None,
) -> str:
    """确定 DuckDB 列类型。契约优先，有实际样本且类型冲突时告警。

    整数样本与声明的 DOUBLE 均视作数值类型。未声明时按样本的整数范围推断。
    声明的类型必须在 DDL 白名单内，调用方仍须先校验列名。
    """
    if declared is not None and declared not in ALLOWED_EXPORT_SQL_TYPES:
        raise ValueError(f"Invalid DuckDB column type: {declared!r}")
    inferred = _infer_sample_column_type(name, records)
    if (declared or inferred) == "DOUBLE":
        for row in records:
            value = row.get(name)
            if type(value) is int:
                try:
                    exact = int(float(value)) == value
                except OverflowError:
                    exact = False
                if not exact:
                    raise ValueError(f"DuckDB column {name!r}: DOUBLE cannot preserve integer precision")
    if declared is None:
        return inferred
    numeric_widening = inferred in {"INTEGER", "BIGINT"} and declared == "DOUBLE"
    if inferred != declared and not numeric_widening and any(row.get(name) is not None for row in records):
        LOGGER.warning("DuckDB 列 %s 的样本类型 %s 与契约 %s 不一致，采用契约", name, inferred, declared)
    return declared


def _infer_sample_column_type(name: str, records: list[dict[str, Any]]) -> str:
    kinds: set[str] = set()
    needs_bigint = False
    fits_bigint = True
    for row in records:
        value = row.get(name)
        if value is None:
            continue
        if isinstance(value, bool):
            kinds.add("bool")
        elif isinstance(value, int):
            kinds.add("int")
            if not -(2**31) <= value < 2**31:
                needs_bigint = True
                if not -(2**63) <= value < 2**63:
                    fits_bigint = False
        elif isinstance(value, float):
            kinds.add("float")
        else:
            return "VARCHAR"
    if not kinds:
        return "VARCHAR"  # 全 NULL——无类型证据，保守 VARCHAR
    if kinds <= {"int"}:
        # Preserve the previous failure for integers beyond signed 64-bit rather
        # than silently delivering rounded floating-point values or text.
        return "BIGINT" if needs_bigint and fits_bigint else "INTEGER"
    if kinds <= {"int", "float"}:
        return "DOUBLE"
    if kinds <= {"bool"}:
        return "BOOLEAN"
    return "VARCHAR"


#: 「分页完整性可疑」的最小页数门槛：页数太少时比值噪声大，不报（W3.2 / §5.2 #6）。
#: 判定规则＝`页数 ≥ 该门槛` 且 `记录数 × 2 < 页数`（每页不足 0.5 条）。
_PAGINATION_GAP_MIN_PAGES = 4


_BASE_DELIVERY_COLUMNS = {"record_id", "source_url", "record_type", "created_at"}


def _flatten_paths(
    prefix: tuple[str, ...], value: Any, output: dict[tuple[str, ...], Any], names_only: bool = False,
) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _flatten_paths((*prefix, str(key)), item, output, names_only)
    elif names_only:
        output[prefix] = None
    elif isinstance(value, (list, tuple)):
        output[prefix] = json.dumps(value, ensure_ascii=False, allow_nan=False)
    else:
        output[prefix] = value


def _delivery_field_names(paths: set[tuple[str, ...]]) -> tuple[dict[tuple[str, ...], str], set[str]]:
    """Keep normal labels; resolve reserved and ambiguous paths consistently across rows."""
    preferred = {path: ".".join(path) for path in paths}
    protected = _BASE_DELIVERY_COLUMNS | set(preferred.values())
    claimed = set(_BASE_DELIVERY_COLUMNS)
    collisions: set[str] = set()
    columns: dict[tuple[str, ...], str] = {}
    for path in sorted(paths, key=lambda item: (preferred[item], len(item), item)):
        label = preferred[path]
        candidate = label
        if candidate in claimed:
            collisions.add(label)
            candidate = "data." + label
            while candidate in protected or candidate in claimed:
                candidate = "data." + candidate
        columns[path] = candidate
        claimed.add(candidate)
    return columns, collisions


#: 与 `services/table_io` 的 `_MAX_CELL_CHARS` 同一个限（Excel 单格 32767，留余量）。
#: ★ 2026-12-03：主交付出口也会截断（实测 40000 → 32700），但**不计数、不警告**；
#: 而 `table_io` 的 CSV/XLSX 写入器**两边都数并且要求告诉用户**。
#: 同一件事在两个出口不一致，就是「导出了一份被静默截断的数据」。
_MAX_CELL_CHARS = 32700


def _excel_cell(value: Any) -> Any:
    """Excel 单元格安全化。

    ★ 2026-11-25：去掉了一行 `value[:32700] if isinstance(value, str) else value`。
    那是**多余的**：`excel_safe` 的默认 `max_length` 就是 32700，返回的字符串
    已经不超过这个长度。再切一次等于对每个单元格多做一次切片 + isinstance。

    实测（50k 行 × 16 列 = 80 万格）：189 ms -> 171 ms，**行为完全一致**
    （含 4 万字符超长值，两边都截到 32700）。
    """
    return excel_safe(value, preserve_integer_precision=True)


def _xlsx_row_cells(
    row: dict[str, Any], headers: list[str], *, literal: Callable[[str], Any] | None = None,
) -> tuple[list[Any], int, int]:
    """Write and account for a row in one pass, using the canonical cell coercion."""
    cells: list[Any] = []
    truncated = text_integers = 0
    for key in headers:
        value = row.get(key, "")
        if isinstance(value, str) and len(value) > _MAX_CELL_CHARS:
            truncated += 1
        cell = _excel_cell(value)
        # The conversion already tests exact integer precision. Count the
        # observed int-to-text transition, without re-running that predicate.
        if isinstance(cell, str):
            if isinstance(value, int):
                text_integers += 1
            elif literal is not None and cell and cell[0] == "#":
                cell = literal(cell)
        cells.append(cell)
    return cells, truncated, text_integers


def _preserve_previous_delivery(
    final: Path, staged: Path, files: dict[str, str], run_id: str | None,
) -> list[str]:
    """Stage recoverable copies of the products an empty delivery is about to replace."""
    stamp = re.sub(r"[^0-9A-Za-z]", "", str(run_id or utcnow()))[:24] or "previous"
    try:
        last = json.loads((final / "summary.json").read_text(encoding="utf-8"))
        prior_files = last["files"]
        if not isinstance(prior_files, dict):
            raise ValueError("invalid files")
        previous_count = int(last["records"])
    except (OSError, ValueError, TypeError, KeyError):
        previous_count, prior_files = -1, {}
    saved = []
    for key, min_lines in (("csv", 2), ("jsonl", 1), ("quality_csv", 2),
                           ("xlsx", 0), ("parquet", 0), ("duckdb", 0)):
        if key not in files:
            continue
        source = final / Path(files[key]).name
        if not source.is_file() or not source.stat().st_size:
            continue
        if min_lines:
            with source.open("r", encoding="utf-8-sig", errors="replace") as handle:
                if sum(1 for _ in islice((line for line in handle if line.strip()), min_lines)) < min_lines:
                    continue
        elif previous_count == 0 and prior_files.get(key) == str(source):
            # This same binary was delivered empty. Never replace the last useful backup with it.
            continue
        # Unknown/missing legacy receipts: preserve the binary rather than silently discard it.
        suffix = 0
        while True:
            leaf = f"{stamp}_{source.name}" if not suffix else f"{stamp}_{suffix}_{source.name}"
            relative = Path("previous") / leaf
            if not require_workspace_path(final / relative, root=final, what="previous delivery").exists():
                break
            suffix += 1
        target = staged / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        saved.append(relative.as_posix())
    return saved


class _DeliveryRecoveryError(RuntimeError):
    """The OS also refused rollback; leave the original products available."""


class _DeliveryReceiptUnknownError(_DeliveryRecoveryError):
    """The public files and rollback material must both stay until the ledger can be checked."""


def _publish_delivery(final: Path, staged: Path, names: list[Path], *,
                      confirm: Callable[[], None] | None = None,
                      cutoff: DeliveryCutoff | None = None) -> None:
    """Commit summary last; if replacing a file fails, roll back already-replaced paths."""
    if cutoff is not None:
        # The delivery lock is held and the complete stage exists. Nothing in
        # the rolling delivery has been touched, not even its rollback links.
        cutoff.check_staged_workspace()
    backups = staged / ".rollback"
    backups.mkdir()
    replaced: list[tuple[Path, Path | None, os.stat_result | None]] = []
    try:
        for name in dict.fromkeys(names):
            target = require_workspace_path(final / name, root=final, what="delivery destination")
            target.parent.mkdir(parents=True, exist_ok=True)
            saved = None
            if target.exists():
                saved = backups / name
                saved.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(target, saved)
                except OSError:
                    if cutoff is not None and cutoff.workspace_bytes_admission is not None:
                        # The stage sample did not include additional backup bytes.
                        # Take a new sample only before the owned copy fallback.
                        info = target.lstat()
                        if (not stat.S_ISREG(info.st_mode)
                                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                            # Hide the failed hard-link's raw filesystem paths.
                            raise ValueError("回滚副本的原文件不是可核验的普通文件") from None
                        cutoff.check_staged_workspace(copy_bytes=info.st_size, copy_directory=saved.parent)
                    shutil.copy2(target, saved)
            source = staged / name
            identity = source.lstat() if confirm is not None else None
            if cutoff is not None:
                # Do not run a client callback over a half-replaced delivery.
                cutoff.check(poll=not replaced)
            source.replace(target)
            replaced.append((target, saved, identity))
        # Expose no plugin interface here. Only the built-in receipt can delay
        # the release of this invocation's rollback material.
        if confirm is not None:
            confirm()
    except _DeliveryReceiptUnknownError as error:
        raise _DeliveryReceiptUnknownError(f"交付回执状态无法确认，请保留有关文件和恢复目录：{backups.relative_to(final)}") from error
    except BaseException:
        locked = []
        for target, saved, identity in reversed(replaced):
            try:
                if identity is not None:
                    # A concurrent replacement or edit must not be overwritten on rollback.
                    current = target.lstat()
                    if (not os.path.samestat(identity, current) or identity.st_size != current.st_size
                            or identity.st_mtime_ns != current.st_mtime_ns):
                        locked.append(str(target))
                        continue
                if saved is None:
                    target.unlink(missing_ok=True)
                else:
                    saved.replace(target)
            except OSError:
                locked.append(str(target))
        if locked:
            raise _DeliveryRecoveryError(
                f"交付回滚被阻止；关闭占用以下文件的程序后重试：{', '.join(locked)}。"
                f"原文件按原有名称保存在 {backups}；新建的文件没有原件。"
            ) from None
        raise


class _DeliveryBounds(NamedTuple):
    pending: int | None
    page_cut: bool | None
    max_pages: int | None
    submissions: dict[str, Any] | None = None
    invalid_submissions: bool = False
    browser_egress_budget_blocked: bool = False

    @property
    def exhausted(self) -> bool | None:
        if self.page_cut or (self.submissions is not None and self.submissions["truncated"]):
            return True
        return None if self.pending and self.invalid_submissions else self.page_cut


def _delivery_page_bounds(
    config: AppConfig, state: StateStore, run_id: str | None, pages_visited: int,
) -> _DeliveryBounds:
    """Report collection-time evidence, not today's config or a later workspace queue."""
    if run_id is None:
        return _DeliveryBounds(None, None, None)  # A cumulative export has no single budget.
    try:
        checkpoint = state.checkpoint(run_id, "crawl", "crawl") or {}
    except (json.JSONDecodeError, RecursionError):
        checkpoint = {}
    crawl = checkpoint.get("payload")
    crawl = crawl if isinstance(crawl, dict) else {}
    frontier = crawl.get("frontier")
    effective = crawl.get("effective_max_pages")
    reached = crawl.get("page_limit_reached")
    if isinstance(frontier, dict) and type(effective) is int and effective >= 0 and isinstance(reached, bool):
        pending = frontier.get("pending", 0)
        if type(pending) is int and pending >= 0:
            submissions = submission_receipt(crawl.get("submission_budget"), crawl.get("processed"), pending)
            return _DeliveryBounds(
                pending, bool(pending and reached), effective, submissions,
                "submission_budget" in crawl and submissions is None,
                browser_egress_budget_blocked=(
                    checkpoint.get("status") == "succeeded" and crawl.get("browser_egress_budget_blocked") is True
                ),
            )
        return _DeliveryBounds(None, None, effective)

    # Old runs may have a queue snapshot and/or the original export receipt.
    # Missing historical evidence is not a zero; current settings cannot reconstruct it.
    row = state.rows("SELECT finished_at,summary_json FROM runs WHERE run_id=?", (run_id,))
    if row and row[0]["finished_at"]:
        summary = safe_json_loads(row[0]["summary_json"], default={})
        summary = summary if isinstance(summary, dict) else {}
        export = summary.get("export")
        receipt = export.get("delivery") if isinstance(export, dict) else None
        receipt = receipt if isinstance(receipt, dict) else {}
        frontier = frontier if isinstance(frontier, dict) else summary.get("frontier")
        old_pending = frontier.get("pending", 0) if isinstance(frontier, dict) else receipt.get("frontier_pending")
        pending = old_pending if type(old_pending) is int and old_pending >= 0 else None
        old_cut = receipt.get("page_budget_exhausted", receipt.get("budget_exhausted"))
        saved = receipt.get("submission_budget")
        submissions = submission_receipt(saved, summary.get("processed"), pending) if pending is not None else None
        return _DeliveryBounds(pending, old_cut if isinstance(old_cut, bool) else None, None, submissions,
                               saved is not None and submissions is None)

    # Live exports invoked outside a completed crawl checkpoint retain their former estimate.
    pending = int(state.stats(run_id)["frontier"].get("pending", 0))
    configured = int(config.section("crawl").get("max_pages", 100) or 0)
    return _DeliveryBounds(pending, bool(pending and configured > 0 and pages_visited >= configured), None)


def _delivery_stream_bounds(state: StateStore, run_id: str) -> dict[str, Any] | None:
    """Use only this run's receipts, never the current source settings."""
    try:
        checkpoint = state.checkpoint(run_id, "stream_budget", "stream_budget")
    except (json.JSONDecodeError, RecursionError):
        checkpoint = None
    proof = checkpoint.get("payload") if isinstance(checkpoint, dict) and checkpoint.get("status") == "succeeded" else None
    if isinstance(proof, dict) and proof.get("source_coverage") == "bounded_observation":
        maximum = proof.get("maximum_events")
        processed = proof.get("processed_events")
        deadline = proof.get("deadline_reached")
        if (type(maximum) is int and type(processed) is int and 0 <= processed <= maximum and maximum > 0
                and type(deadline) is bool and proof.get("event_limit_reached") is (processed == maximum)
                and type(proof.get("skipped_seed")) is bool):
            return {
                "stream_coverage": "bounded_observation",
                "stream_event_limit": maximum, "stream_events": processed,
                "budget_exhausted": deadline or processed == maximum,
            }

    # Older runs saved arrivals, but never the run-wide allowance. One valid
    # arrival proves the collection kind, not the number or completeness.
    rows = state.rows(
        "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='stream_event' "
        "AND status='succeeded' LIMIT 1", (run_id,),
    )
    if rows:
        legacy = safe_json_loads(rows[0]["payload_json"], default={})
        event = legacy.get("event_number") if isinstance(legacy, dict) else None
        if type(event) is int and event >= 1:
            return {"stream_coverage": "bounded_observation", "budget_exhausted": None}
    return None


def export_all(config: AppConfig, state: StateStore, run_id: str | None = None) -> dict[str, Any]:
    """Record actual delivery boundaries when exporting a specific run."""
    source = config.section("source").get("sse_response_stream")
    if isinstance(source, dict) and "event_identity" in source:
        from .ordered_sse import require_ordered_export_candidate

        require_ordered_export_candidate(state, run_id)
    return _observed_export(config, state, run_id)


def _observed_export(config: AppConfig, state: StateStore, run_id: str | None,
                     *, destination: Path | None = None,
                     confirm: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    if run_id is None:
        return _export_delivery(config, state, run_id)
    with state.observed_step(run_id, "export", "delivery") as outcome:
        summary = _export_delivery(config, state, run_id, destination=destination, confirm=confirm)
        paths = {Path(name) for name in summary["files"].values() if Path(name).is_file()}
        outcome.update(records=summary["records"], files=len(paths),
                       output_bytes=sum(path.stat().st_size for path in paths))
        return summary


def _write_rows(handle: Any, headers: list[str], rows: Iterable[dict[str, Any]]) -> int:
    """按 ``headers`` 顺序写一批 dict 到 CSV（等价于 `DictWriter`，但快约 2x）。

    ★ 2026-11-27 实测（30k 行 × 9 列）：

         DictWriter + 每行临时 dict : 31.0 ms
         csv.writer + 按序取值      : 14.6 ms
         逐字节相同                 : True（用 `getvalue()` 直接比对过）

    ★ 为什么等价：`DictWriter.writerows` 内部也是"按 fieldnames 顺序取值 + 走
      `csv.writer`"。差别只在它每行先 `dict` 查一遍 `restval` 再转成 list，
      而我们直接按序取值。缺失键都落到 `""`（与 `restval=""` 一致）。

    ★ 为什么**不**在 `excel_safe` 上再动手：实测反而更慢（见 `core/utils.py` 的注释）。
    """
    writer = csv.writer(handle)
    writer.writerow(headers)
    # ★ 2026-12-03：**返回被截断的单元格数**。此前这里默默 `excel_safe` 就完事，
    #   而 `table_io` 的 CSV/XLSX 写入器两边都会数并且告诉用户。同一件事不能两个出口不一样。
    truncated = 0
    for row in rows:
        values = [row.get(key, "") for key in headers]
        for value in values:
            if isinstance(value, str) and len(value) > _MAX_CELL_CHARS:
                truncated += 1
        writer.writerow([excel_safe(value) for value in values])
    return truncated


def _sanitize_response_row(
    row: dict[str, Any], privacy: DeliveryPrivacy, redactions: Counter[str],
) -> dict[str, Any]:
    # The same URL protection must apply whether CSV streams or XLSX reuses the list.
    return cast("dict[str, Any]", privacy.sanitize(
        {**row, "final_url": redact_log_text(str(row.get("final_url") or ""))}, counts=redactions,
    ))


def _write_streamed_responses(
    handle: Any, rows: Iterator[dict[str, Any]], privacy: DeliveryPrivacy, redactions: Counter[str],
) -> tuple[int, int]:
    count = 0

    def sanitized() -> Iterator[dict[str, Any]]:
        nonlocal count
        for row in rows:
            count += 1
            yield _sanitize_response_row(row, privacy, redactions)

    clean = sanitized()
    first = next(clean, None)
    headers = list(first) if first is not None else list(DELIVERY_RESPONSE_COLUMNS)
    csv_rows = chain((first,), clean) if first is not None else clean
    truncated = _write_rows(handle, headers, csv_rows)
    return count, truncated


_WINDOWS_STAGE_CLEANUP = os.name == "nt"
_STAGE_CLEANUP_DELAYS = (0.05, 0.10)

#: ★ 2026-12-09：交付临时目录的删除入口（**模块级接缝**，测试只替换它）。
#:
#:   此前测试把桩打在 ``exporters.shutil`` 上 —— ``exporters.shutil`` 就是**全局 shutil
#:   模块本身**，于是同进程里任何别的 ``shutil.rmtree`` 调用（最典型的是
#:   ``tests/unit/conftest.py`` 收尾的 ``remove_work_dir()``，它带 ``ignore_errors=True``）
#:   都会拿到不认该参数的假实现。2026-12-09 的 Windows CI 实测：13 条用例全绿，却报
#:   **12 条「ERROR at teardown」**（``TypeError: ... got an unexpected keyword argument
#:   'ignore_errors'``）—— 与被测对象毫无关系，本地又因 ``work/`` 不存在而复现不出。
#:
#:   与 ``tests/unit/tools/test_workspace_clean.py`` 的 ``_WALK`` 接缝同一条规约：
#:   **不得替换进程级标准库**。反向断言见该测试文件末尾的
#:   ``test_stage_cleanup_seam_leaves_global_shutil_untouched``。
_RMTREE: Callable[..., None] = shutil.rmtree


def _remove_delivery_stage(final: Path, stage: Path, original: os.stat_result) -> None:
    """Retry only a transient Windows refusal on this invocation's own staging directory."""
    if stage.parent != final or not stage.name.startswith(".delivery-"):
        raise OSError("交付临时目录的位置已变更，未清理")
    for attempt in range(len(_STAGE_CLEANUP_DELAYS) + 1):
        current = stage.lstat()
        if (not original.st_ino or not stat.S_ISDIR(current.st_mode)
                or getattr(current, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not os.path.samestat(original, current)):
            raise OSError("交付临时目录已变更，未清理")
        try:
            _RMTREE(stage)
            return
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            transient = winerror in (32, 145) or (winerror is None and exc.errno == errno.ENOTEMPTY)
            if not _WINDOWS_STAGE_CLEANUP or not transient or attempt == len(_STAGE_CLEANUP_DELAYS):
                raise
            # A failing generator frame can remain referenced by the active exception
            # traceback until GC; collecting before retry releases its open spill/CSV
            # handles so an interrupted export does not leave its private stage behind.
            gc.collect()
            sleep(_STAGE_CLEANUP_DELAYS[attempt])




def _delivery_stage_owner_alive(stage: Path) -> bool:
    try:
        pid = int((stage / ".owner.pid").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.CDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _cleanup_stale_delivery_stages(final: Path) -> None:
    """Remove interrupted export stages after we own the workspace delivery lock."""
    try:
        candidates = [p for p in final.iterdir()
                      if p.name.startswith(".delivery-") and not p.is_symlink() and p.is_dir()]
    except OSError:
        return
    for candidate in candidates:
        if _delivery_stage_owner_alive(candidate):
            continue
        try:
            _RMTREE(candidate)
        except OSError as exc:
            LOGGER.warning("无法清理上次中断的交付临时目录 %s：%s", candidate.name, type(exc).__name__)

def _verified_prior_run(state: StateStore, workspace: Path, run_id: str) -> str | None:
    from ..services.verified_delivery import verified_rolling_delivery

    # Only the most recent successful predecessor of this task is a valid
    # reason to prolong the life of our already-created rollback material.
    # No selection from mutable summary names or another task's work.
    rows = state.rows("""
        SELECT p.run_id
          FROM runs p JOIN run_identities pi ON p.run_id=pi.run_id
          JOIN run_identities ci ON ci.task_key=pi.task_key
          JOIN runs c ON ci.run_id=c.run_id
         WHERE c.run_id=? AND p.rowid<c.rowid
           AND p.status='succeeded'
         ORDER BY p.rowid DESC
    """, (run_id,))
    for row in rows:
        previous = str(row["run_id"])
        if verified_rolling_delivery(workspace, previous):
            return previous
    return None


def _release_terminal_stage(
    workspace: Path, final: Path, stage: Path, identity: os.stat_result, lock: Path, run_id: str,
) -> None:
    from ..services.verified_delivery import verified_rolling_delivery

    try:
        if require_workspace_path(lock, root=workspace) != lock:
            raise ValueError("终态交付锁路径已变化")
        with file_lock(lock, timeout=0.0, busy_message="同一工作区正在交付，保留上一次回滚材料"):
            if verified_rolling_delivery(workspace, run_id):
                _remove_delivery_stage(final, stage, identity)
            else:
                LOGGER.warning("终态的交付文件未能按回执核验；保留上一份交付的回滚材料")
    except (OSError, RuntimeError, ValueError) as problem:
        # This is after finish_run. A cleanup diagnostic cannot turn a
        # committed terminal receipt into a failed or retryable delivery.
        LOGGER.warning("终态后的回滚目录未清理（%s）", type(problem).__name__)


def _export_delivery(config: AppConfig, state: StateStore, run_id: str | None = None,
                     *, destination: Path | None = None,
                     confirm: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    final = validate_default_export_directory(config.workspace)
    if destination is not None:
        parent = final / "delivery-attempts"
        target = require_workspace_path(destination, root=parent, what="required delivery generation")
        if target != destination or target.parent != parent or not target.name.startswith("required-") or not target.is_dir():
            raise ValueError("独立交付目录的位置已变更")
        final = target
    final.mkdir(parents=True, exist_ok=True)
    lock = require_workspace_path(config.workspace / ".export-delivery.lock", root=config.workspace,
                                  what="delivery lock")
    with file_lock(lock, busy_message="同一工作区正在交付，请稍后重试"):
        _cleanup_stale_delivery_stages(final)
        stage = Path(tempfile.mkdtemp(prefix=".delivery-", dir=final))
        (stage / ".owner.pid").write_text(str(os.getpid()), encoding="utf-8")
        identity = stage.lstat()
        primary: BaseException | None = None
        deferred = False
        try:
            if confirm is not None:
                cutoff = DeliveryCutoff.for_run(state, run_id)
                prior = _verified_prior_run(state, config.workspace, run_id) if (
                    destination is None and cutoff is not None and run_id is not None
                    and retain_verified_previous_requested(config.section("outputs"))
                ) else None
                result = _stage_delivery(config, state, run_id, final, stage, confirm=confirm)
                if prior is not None and cutoff is not None and run_id is not None:
                    # Commit of export_input alone is not a finished run.
                    # The ordinary run still owns this path; use its existing
                    # terminal handoff, never a second durable owner file.
                    cutoff.retain_until_terminal(
                        lambda: _release_terminal_stage(config.workspace, final, stage, identity, lock, run_id),
                    )
                    deferred = True
                    LOGGER.info("终态前保留已核验的上一份交付回滚材料")
                return result
            return _stage_delivery(config, state, run_id, final, stage)
        except BaseException as exc:
            primary = exc
            raise
        finally:
            # A failed rollback leaves the only recoverable originals here.
            if not deferred and not isinstance(primary, _DeliveryRecoveryError):
                try:
                    _remove_delivery_stage(final, stage, identity)
                except OSError as cleanup:
                    winerror = getattr(cleanup, "winerror", None)
                    code = (f"WinError {winerror}" if winerror is not None
                            else errno.errorcode.get(cleanup.errno or 0, type(cleanup).__name__))
                    note = f"交付临时目录未清理：{stage.name}（{code}）"
                    if primary is None:
                        note = f"交付输出已生成；{note}"
                    LOGGER.warning("%s", note)
                    if primary is None:
                        # OSError.__str__ includes the absolute filename even if its note does not.
                        visible = type(cleanup)(cleanup.errno, note) if cleanup.errno is not None else type(cleanup)(note)
                        if winerror is not None:
                            # ★ 2026-12-09：OSError.winerror 是 Windows 专属属性，而本仓 mypy 钉了
                            #   platform="linux"（见 pyproject 注释：让本地与 CI 分析环境一致）⇒ 直接赋值
                            #   会报 attr-defined。用 setattr 与本仓既有做法（plugin_subprocess.py）一致，
                            #   且不依赖具体 mypy 版本对「给平台专属属性赋值」的判定差异（本地 2.3.1 报、
                            #   CI 2.4.1 的判定未在本地复现 —— 用 type: ignore 会赌其中一个版本）。
                            setattr(visible, "winerror", winerror)  # noqa: B010 - 绕过 mypy 平台专属属性限制
                        raise visible from None
                    primary.add_note(note)
            # A dead owner can become visible only after the process handle is
            # released; sweep again after this stage has been removed.
            _cleanup_stale_delivery_stages(final)


def _quality_rows(labels: list[RecordLabel], evidence_rows: list[Any]) -> Generator[dict[str, Any], None, None]:
    for label, evidence in zip(labels, evidence_rows, strict=True):
        counts = record_quality_counts([evidence])
        quality = evidence.get("_quality", {}) if isinstance(evidence, dict) else {}
        assessed = counts["assessed"] == 1
        yield {
            "record_id": label.record_id, "run_id": label.run_id,
            "status": "unassessed" if not assessed else "review_required" if counts["review"] else "valid",
            "score": quality.get("score") if assessed else None,
            "review_required": bool(counts["review"]) if assessed else None,
            "validation_errors": json.dumps(quality.get("validation_errors", []), ensure_ascii=False) if assessed else "",
            "missing_required": json.dumps(quality.get("missing_required", []), ensure_ascii=False) if assessed else "",
            "duplicate": bool(counts["duplicates"]) if assessed else None,
            "anomalies": json.dumps(quality.get("anomalies", []), ensure_ascii=False) if assessed else "",
        }


def _project_delivery_record(
    row: dict[str, Any], privacy: DeliveryPrivacy, redactions: Counter[str],
) -> tuple[RecordLabel, Any, Any]:
    """Project one stored row; the caller owns the only delivery redaction tally."""
    data, evidence = privacy.record(json.loads(row["data_json"]), json.loads(row["evidence_json"]), redactions)
    # All formats must use the same sanitized URL and count it only once.
    source = privacy.sanitize(redact_log_text(str(row["source_url"] or "")), counts=redactions)
    label = RecordLabel(row["record_id"], row["run_id"], source, row["record_type"], row["created_at"])
    return label, data, evidence


class _ReplayField:
    """A bounded lazy view over the sanitized spill written during the one record read."""

    __slots__ = ("_path", "_field", "count")

    def __init__(self, path: Path, field: str) -> None:
        self._path = path
        self._field = field
        self.count = 0

    def __len__(self) -> int:
        return self.count

    def __iter__(self) -> Iterator[Any]:
        with self._path.open("rb") as stream:
            while True:
                try:
                    item = pickle.load(stream)
                except EOFError:
                    return
                if self._field == "label":
                    yield RecordLabel(**item["label"])
                elif self._field == "data":
                    yield item["data"]
                else:
                    yield item["evidence"]


def _stage_delivery(config: AppConfig, state: StateStore, run_id: str | None,
                    final: Path, output: Path, *,
                    confirm: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    from ..quality.delivery_privacy import delivery_privacy
    from ..services.atomic_output import atomic_output

    privacy = delivery_privacy(config)
    redactions: Counter[str] = Counter()
    where, params = (" WHERE run_id=?", (run_id,)) if run_id else ("", ())
    outputs = config.section("outputs")
    files: dict[str, str] = {}
    verify_jsonl = verify_jsonl_requested(outputs)
    # Keep only the missing provenance field, and only when readback is requested.
    fingerprints: list[str] | None = [] if verify_jsonl else None
    verify_report = verify_artifact_report_requested(outputs)
    verify_csv = verify_records_csv_requested(outputs)
    verify_xlsx = verify_records_xlsx_requested(outputs)
    verify_parquet = verify_records_parquet_requested(outputs)
    materialize = bool(verify_jsonl or verify_csv or verify_xlsx or verify_parquet
                       or outputs.get("parquet", False) or outputs.get("duckdb", False))
    projection_cutoff = None
    if confirm is not None and fingerprints is not None and verify_csv:
        owner = DeliveryCutoff.for_run(state, run_id)
        # The existing workspace-cap opt-in is set only for the ordinary
        # native local CSV/JSONL writer, not guest or manual export.
        if owner is not None and owner.workspace_bytes_admission is not None:
            projection_cutoff = owner
            projection_cutoff.check()
    longest_jsonl_line = 0
    record_count = 0
    grain_counts: dict[str, int] = {}
    spool_path: Path | None = None
    if materialize:
        labels: Any = []
        # The report still needs the parsed objects. Keep them, not a second copy
        # of every raw string, flattened field dictionary and quality row.
        parsed_data: Any = []
        parsed_evidence: Any = []
    else:
        # Default CSV/JSONL/XLSX export spills the sanitized projection once instead
        # of retaining every record, evidence object and label in memory.
        output.mkdir(parents=True, exist_ok=True)
        fd, spool_name = tempfile.mkstemp(prefix=".delivery-records-", suffix=".jsonl", dir=output)
        spool_path = Path(spool_name)
        labels = _ReplayField(spool_path, "label")
        parsed_data = _ReplayField(spool_path, "data")
        parsed_evidence = _ReplayField(spool_path, "evidence")
    first_paths: dict[tuple[str, ...], None] = {}
    with ExitStack() as resources:
        spool_stream = None if spool_path is None else resources.enter_context(
            open(fd, "wb")
        )
        jsonl = None
        if outputs.get("jsonl", True):
            path = output / "records.jsonl"
            staged = resources.enter_context(atomic_output(path, {}))
            jsonl = resources.enter_context(staged.open("w", encoding="utf-8"))
            files["jsonl"] = str(path)
            encode_record = json.JSONEncoder(ensure_ascii=False, allow_nan=False).encode
        from .live_export import active_export

        live = active_export.get()
        if live is not None and live.privacy != privacy:
            live = None
        for row in resources.enter_context(state.delivery_record_rows(run_id, include_resumed=True)):
            line = live.lookup(row, redactions) if live is not None and jsonl is not None else None
            if line is None:
                label, data, evidence = _project_delivery_record(row, privacy, redactions)
            else:
                prepared = json.loads(line)
                label = RecordLabel(row["record_id"], row["run_id"], prepared["source_url"],
                                    row["record_type"], row["created_at"])
                data, evidence = prepared["data"], prepared["evidence"]
                del prepared
            del row["data_json"], row["evidence_json"]
            if spool_stream is not None:
                pickle.dump({
                    "label": label._asdict(), "data": data, "evidence": evidence,
                }, spool_stream, protocol=5)
            record_count += 1
            kind = str(label.record_type or "")
            if kind:
                grain_counts[kind] = grain_counts.get(kind, 0) + 1
            if materialize:
                labels.append(label)
                parsed_data.append(data)
                parsed_evidence.append(evidence)
            if jsonl is not None:
                # JSONL already validates every value. Do not serialize arrays
                # again merely to discover which columns the table will use.
                _flatten_paths((), data, first_paths, names_only=True)
                if fingerprints is not None:
                    fingerprints.append(row["request_fingerprint"])
                row.update(source_url=label.source_url, data=data, evidence=evidence)
                written = jsonl.write((line if line is not None else encode_record(row)) + "\n")
                if fingerprints is not None:
                    longest_jsonl_line = max(longest_jsonl_line, written)
            else:
                # Preserve strict nested-array validation even with no table output.
                fields: dict[tuple[str, ...], Any] = {}
                _flatten_paths((), data, fields)
                for field in fields:
                    first_paths.setdefault(field, None)
            # Do not poll an external callback while our cursor is open.
            if projection_cutoff is not None and record_count % 256 == 0:
                projection_cutoff.check()
    if projection_cutoff is not None:
        projection_cutoff.check()
    if not materialize:
        labels.count = record_count
        parsed_data.count = record_count
        parsed_evidence.count = record_count

    # A late literal dotted key or a reserved name can rename an earlier
    # nested column. Resolve all paths before producing the first table row.
    columns_by_path, flat_key_collisions = _delivery_field_names(set(first_paths))
    column_path_overrides = [
        {"field_path": list(path), "column": column}
        for path, column in columns_by_path.items()
        if ".".join(path) in flat_key_collisions
    ]

    def flat_rows() -> Generator[dict[str, Any], None, None]:
        for label, payload in zip(labels, parsed_data, strict=True):
            flat: dict[str, Any] = {
                "record_id": label.record_id, "source_url": label.source_url,
                "record_type": label.record_type, "created_at": label.created_at,
            }
            values: dict[tuple[str, ...], Any] = {}
            _flatten_paths((), payload, values)
            flat.update((columns_by_path[key], value) for key, value in values.items())
            yield flat

    # Only the analytical backends need to inspect the complete table.
    records = list(flat_rows()) if outputs.get("duckdb", False) or outputs.get("parquet", False) else []
    quality_headers = ["record_id", "run_id", "status", "score", "review_required",
                       "validation_errors", "missing_required", "duplicate", "anomalies"]
    optional_warnings: list[str] = []
    #: 被截断的单元格数（**按格式分开计**）。
    #:
    #: ★ 2026-12-03：不能合用一个计数器 —— CSV 与 XLSX 写的是**同一条数据**，
    #: 合计会把一个超长单元格报成「2 个」（实测）。
    csv_truncated_cells = 0
    xlsx_truncated_cells = 0
    # 交付列名冲突的告警：在产物列表就绪后统一追加（循环里只收集冲突名）
    if flat_key_collisions:
        optional_warnings.append(
            "字段名与基础列冲突或路径重名，已改名保留（不覆盖）：" + "、".join(sorted(flat_key_collisions))
        )
    extract_fields = config.section("extract").get("fields", {})
    headers = list(dict.fromkeys([
        "record_id", "source_url", "record_type", "created_at",
        *(str(key) for key in extract_fields if isinstance(extract_fields, dict)),
        *(columns_by_path[key] for key in first_paths),
    ]))
    duckdb_plan = None
    if outputs.get("duckdb", False):
        try:
            import duckdb
        except ImportError:
            optional_warnings.append(
                "DuckDB output was requested but duckdb is unavailable; install omnicrawler-platform[storage]"
            )
        else:
            columns = _validate_column_names(headers or ["record_id"])
            rules = config.section("extract").get("fields")
            declared_types = export_types_from_rules(rules if isinstance(rules, dict) else None)
            for base_column in _BASE_DELIVERY_COLUMNS:
                declared_types.pop(base_column, None)
            typed = ", ".join(
                f'"{name}" {_infer_column_type(name, records, declared_types.get(name))}'
                for name in columns
            )
            duckdb_plan = columns, declared_types, typed
    # ★ 2026-11-27：两种粒度混在一张表里时，**必须说出来**。
    #
    #   实测（thunderbit.com）：30 条列表项 + 1 条整页信息，并成一张宽表后
    #   有 29 行在「产品定价」等列上全空。这不报错、也不丢数据，但用户拿到
    #   一张空列过半的表，只会以为「定价没抓到」。
    #
    #   为什么选择**单表 + 告警**而不是拆成两个文件：
    #     · 下游（Excel / 数据库 / 脚本）习惯一次读一个表，拆成两个文件要改消费方；
    #     · `record_type` 本来就是独立列，按它过滤是一行 pandas/SQL 的事；
    #     · 拆文件的代价是「用户不知道还有一个隐藏文件」，而告警是可读的。
    _grain_counts = grain_counts
    if len(_grain_counts) > 1:
        _detail = "、".join(f"{k}={v} 条" for k, v in sorted(_grain_counts.items()))
        optional_warnings.append(
            f"本次结果含多种记录粒度（{_detail}）。它们在**同一张表**里用 `record_type` 区分："
            "列表项与整页信息是两种不同层次的数据，整页信息只占一行、其余行的对应列为空，"
            "这是正常的，不是没抓到；按 `record_type` 过滤即可分开使用。"
        )
    # S3.4.1 ②：CSV 列按字段定义顺序（extract.fields 键序），附加列按首次出现顺序
    if outputs.get("csv", True):
        path = output / "records.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            if records:
                csv_truncated_cells += _write_rows(handle, headers, records)
            else:
                with closing(flat_rows()) as csv_rows:
                    csv_truncated_cells += _write_rows(handle, headers, csv_rows)
        files["csv"] = str(path)
        quality_path = output / "record_quality.csv"
        with quality_path.open("w", encoding="utf-8-sig", newline="") as handle:
            with closing(_quality_rows(labels, parsed_evidence)) as quality_rows_iter:
                csv_truncated_cells += _write_rows(handle, quality_headers, quality_rows_iter)
        files["quality_csv"] = str(quality_path)


    # Default verified JSONL does not write response details. Keep the same
    # audited read, but avoid fetching and sanitizing rows no product consumes.
    count_responses_only = (
        type(state) is StateStore
        and bool(run_id)
        and confirm is not None
        and verify_jsonl
        and fingerprints is not None
        and outputs.get("jsonl") is True
        and outputs.get("csv") is False
        and outputs.get("xlsx") is False
        and not outputs.get("parquet")
        and not outputs.get("duckdb")
        and not (verify_csv or verify_xlsx or verify_parquet)
        and privacy.enabled is False
        and DeliveryCutoff.for_run(state, run_id) is not None
    )
    stream_response_csv = (
        type(state) is StateStore and run_id is not None and bool(run_id)
        and not config.trial and str(config.section("source").get("kind", "")).lower() == "file"
        and final == config.workspace.resolve() / "output"
        and outputs.get("csv") is True and outputs.get("xlsx") is False
        and not outputs.get("parquet") and not outputs.get("duckdb")
    )
    response_rows: list[dict[str, Any]] = []
    response_headers = list(DELIVERY_RESPONSE_COLUMNS)
    if stream_response_csv and run_id is not None:
        # No workbook consumes these rows. Keep one same-run cursor rather than
        # materializing all response metadata before writing the staged CSV.
        response_path = output / "responses.csv"
        with (state.delivery_response_rows(run_id) as rows,
              response_path.open("w", encoding="utf-8-sig", newline="") as handle):
            response_count, truncated = _write_streamed_responses(handle, rows, privacy, redactions)
        csv_truncated_cells += truncated
        files["responses_csv"] = str(response_path)
    else:
        select = ", ".join(DELIVERY_RESPONSE_COLUMNS)
        response_rows = state.rows(
            (
                f"SELECT COUNT(*) AS response_count FROM responses{where}"
                if count_responses_only
                else f"SELECT {select} FROM responses{where} ORDER BY id"
            ),
            params,
        )
        response_count = (
            response_rows.pop()["response_count"] if count_responses_only else len(response_rows)
        )
        # Workbook compatibility still needs its re-iterable list. Replace
        # entries so the raw and sanitized collections do not grow together.
        for index in range(len(response_rows)):
            response_rows[index] = _sanitize_response_row(response_rows[index], privacy, redactions)
        if response_rows:
            response_headers = list(response_rows[0])
    error_rows = state.rows(f"SELECT url, stage, error_type, message, retryable, created_at FROM errors{where} ORDER BY id", params)
    # ★ 2026-12-03：**导出交付物里不得出现 URL 内嵌凭据**。
    #   `errors.csv` 直接写了 `errors.url`，而那一列就是种子 URL 原样 —— 实测：
    #
    #       https://alice:tok_CSV123@127.0.0.1:1/x,policy,PermissionError,...
    #
    #   而导出交付物是要发出去/归档的东西。同一份输出里其他文件
    #   （records / responses / summary）都已脱敏，只有这一张漏了。
    #
    # ★★ 2026-12-03（第二次）：上一次只挡了 `user:pass@host` 形式，
    #   **查询参数里的凭据仍然原样导出**。实测：
    #
    #       seeds: ["https://example.invalid/x?api_key=tok_EC_88"]
    #       errors.csv -> …,https://example.invalid/x?api_key=tok_EC_88,…
    #
    #   原因：`redact_url()` 只处理 userinfo，不看查询参数；
    #   而 `redact_log_text()` 两个都处理（实测对比确认）。
    #   导出交付物是要发出去的 —— 这里必须用**严格的那个**。
    #
    # ★★ 2026-12-03（第三次，实测）：上两次只处理了 `url` 列，
    #   而 **`message` 列一直是明文**。实测：
    #
    #       errors.csv -> …,ConnectionError,请求失败: https://alice:tok_ERRMSG_9@…?api_key=tok_ERRQ_9,…
    #       xlsx 「错误记录」sheet -> 同一句明文
    #
    #   `message` 存的是 `str(exc)`，而异常文本里带 URL 是极常见的（`请求 {url} 失败`）。
    #   只遮 `url` 列等于只堵了一半。
    #
    #   现在对**整行的所有字符串值**过一遍（对正常值无副作用：
    #   `stage` / `error_type` 是标识符，不含 URL）。
    error_rows = [
        privacy.sanitize({
            key: (redact_log_text(value) if isinstance(value, str) else value)
            for key, value in row.items()
        }, counts=redactions)
        for row in error_rows
    ]
    error_headers = list(error_rows[0]) if error_rows else ["url", "stage", "error_type", "message", "retryable", "created_at"]
    if outputs.get("csv", True):
        if not stream_response_csv:
            response_path = output / "responses.csv"
            with response_path.open("w", encoding="utf-8-sig", newline="") as handle:
                csv_truncated_cells += _write_rows(handle, response_headers, response_rows)
            files["responses_csv"] = str(response_path)

        error_path = output / "errors.csv"
        with error_path.open("w", encoding="utf-8-sig", newline="") as handle:
            csv_truncated_cells += _write_rows(handle, error_headers, error_rows)
        files["errors_csv"] = str(error_path)

    if outputs.get("xlsx", True):
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill
        except ImportError:
            if verify_xlsx:
                raise ValueError("outputs.verify_records_xlsx 需要 openpyxl，未发布本次结果") from None
            # S2.5.24：xlsx 缺 openpyxl 显式告警（与 parquet/duckdb 一致），不再静默丢弃
            LOGGER.warning(
                "xlsx 导出已启用但未安装 openpyxl；跳过 xlsx（pip install openpyxl）"
            )
        else:
            # ★ 2026-11-25：改用 **write_only 模式**（实测 8.19x）。
            #
            # 默认 Workbook 每写一个单元格都会构造 Cell 对象并跑一遍
            # `check_string` / `_bind_value`，2 万条 × 8 列 = 16 万次 —— 实测
            # 20k 行 717 ms，其中 1.76 s 累计在 `openpyxl.writer.excel.save`
            # 的逐格构造上。write_only 直接把值流式写进 XML，不保留单元格对象：
            #
            #     普通 Workbook :  717 ms
            #     write_only    :   88 ms   -> 8.19x
            #
            # 限制与处理：
            #   * write_only 下**没有 `workbook.active`**，必须 create_sheet；
            #   * 表头样式不能用 `sheet[1]` 回读，得先造 `WriteOnlyCell` 再 append；
            #   * `freeze_panes` / 多 sheet / 样式**都保留**（已实测读回验证）。
            from openpyxl.cell import WriteOnlyCell
            from openpyxl.cell.cell import ERROR_CODES

            workbook = Workbook(write_only=True)
            sheet = workbook.create_sheet("结构化记录")
            sheet.freeze_panes = "A2"

            def literal_text(value: str) -> Any:
                # Only openpyxl's error codes need an explicitly typed cell.
                if value not in ERROR_CODES:
                    return value
                text = WriteOnlyCell(sheet, value=value)
                text.data_type = "s"
                return text

            header_cells = []
            for name in headers:
                cell = WriteOnlyCell(sheet, value=name)
                # A column name is text, including error- or formula-like labels.
                cell.data_type = "s"
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="1F4E78")
                header_cells.append(cell)
            sheet.append(header_cells)
            # S3.4.1 ⑦：xlsx 行上限保护（Excel 单表 1,048,576 行硬限）
            XLSX_ROW_LIMIT = 1_000_000
            # ★ 2026-12-03：**行截断也要进 summary**。
            #
            #   此前这里只写 `LOGGER.warning` —— 而那个\u65e5志在 GUI 里是折叠的\uff0c
            #   用户拿到一份少了行的 xlsx，summary 里一个字都没说。
            #   ★ 与单元格截断同一个道理：**静默截断 = 拿到错东西**。
            if len(labels) > XLSX_ROW_LIMIT:
                LOGGER.warning(
                    "xlsx 记录数 %d 超过单表上限 %d，超出部分已截断", len(labels), XLSX_ROW_LIMIT
                )
                optional_warnings.append(
                    f"XLSX 表格有 {len(labels) - XLSX_ROW_LIMIT} 行超过单表上限"
                    f"（{XLSX_ROW_LIMIT} 行），已截断。"
                    "CSV / JSONL 不受此限制，完整记录从那里取。"
                )
            text_integer_cells = 0
            if records:
                for row in islice(records, XLSX_ROW_LIMIT):
                    cells, truncated, integers = _xlsx_row_cells(row, headers, literal=literal_text)
                    xlsx_truncated_cells += truncated
                    text_integer_cells += integers
                    sheet.append(cells)
            else:
                with closing(flat_rows()) as xlsx_rows:
                    for row in islice(xlsx_rows, XLSX_ROW_LIMIT):
                        cells, truncated, integers = _xlsx_row_cells(row, headers, literal=literal_text)
                        xlsx_truncated_cells += truncated
                        text_integer_cells += integers
                        sheet.append(cells)
            quality_sheet = workbook.create_sheet("质量与复核")
            quality_sheet.freeze_panes = "A2"
            quality_sheet.append(quality_headers)
            response_sheet = workbook.create_sheet("抓取清单")
            response_sheet.append(response_headers)
            error_sheet = workbook.create_sheet("错误记录")
            error_sheet.append(error_headers)
            # ★ 2026-12-03：三个辅助 sheet 同样要计截断 —— 它们也用同一个 `_excel_cell`。
            #   只给主 sheet 计数，就是「同一件事只算一半」。
            for sheet_rows, sheet_obj, sheet_headers in (
                (_quality_rows(labels, parsed_evidence), quality_sheet, quality_headers),
                (response_rows, response_sheet, response_headers),
                (error_rows, error_sheet, error_headers),
            ):
                if hasattr(sheet_rows, "close"):
                    with closing(sheet_rows) as managed_rows:
                        for row in islice(managed_rows, XLSX_ROW_LIMIT):
                            cells, truncated, integers = _xlsx_row_cells(row, sheet_headers)
                            xlsx_truncated_cells += truncated
                            text_integer_cells += integers
                            sheet_obj.append(cells)
                else:
                    for row in islice(sheet_rows, XLSX_ROW_LIMIT):
                        cells, truncated, integers = _xlsx_row_cells(row, sheet_headers)
                        xlsx_truncated_cells += truncated
                        text_integer_cells += integers
                        sheet_obj.append(cells)
            if text_integer_cells:
                optional_warnings.append(f"XLSX: preserved {text_integer_cells} long integer cells as text")
            path = output / "extraction_results.xlsx"
            try:
                workbook.save(path)
            except (PermissionError, OSError) as exc:
                # S3.4.1 ⑧：文件被占用/不可写时友好错误，不再裸抛
                raise RuntimeError(
                    f"无法写入 Excel 文件 {path}——文件可能被其他程序占用或目录不可写: {exc}"
                ) from exc
            files["xlsx"] = str(path)

    parquet_plan = None
    if verify_parquet:
        from .parquet_readback import plan_records_parquet

        cutoff = DeliveryCutoff.for_run(state, run_id) if confirm is not None else None
        parquet_plan = plan_records_parquet(labels, parsed_data, cutoff.check if cutoff is not None else None)
    if outputs.get("parquet", False):
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError:
            if verify_parquet:
                raise ReadbackSurface.PARQUET.rejection("records.parquet 读回复核需要已安装 pyarrow，未发布本次结果") from None
            optional_warnings.append(
                "Parquet output was requested but pyarrow is unavailable; install omnicrawler-platform[storage]"
            )
        else:
            # S3.4.1 ③：parquet 保留原始类型（不再全 str 化），pyarrow 自动推断
            from ..services.table_io._parquet import _parquet_chunk_table

            table = _parquet_chunk_table(records) if records else pa.table({"record_id": pa.array([], type=pa.string())})
            path = output / "records.parquet"
            pq.write_table(table, path, compression="zstd")
            files["parquet"] = str(path)

    if duckdb_plan is not None:
        columns, declared_types, typed = duckdb_plan
        path = output / "analytics.duckdb"
        prior_db = final / path.name
        if prior_db.is_file():
            if Path(str(prior_db) + ".wal").exists():
                raise ValueError("DuckDB delivery has pending writes; close the database and retry")
            shutil.copy2(prior_db, path)  # preserve non-record tables in an existing delivery
        placeholders = ", ".join("?" for _ in columns)
        connection = duckdb.connect(str(path))
        try:
            connection.begin()
            connection.execute("DROP TABLE IF EXISTS records")
            connection.execute(f"CREATE TABLE records ({typed})")
            if records:
                # S3.4.1 ③：保留原始类型插入（不再全 str 化）
                connection.executemany(
                    f"INSERT INTO records VALUES ({placeholders})",
                    [[row.get(key) for key in columns] for row in records],
                )
            connection.commit()
        except duckdb.ConversionException:
            connection.rollback()
            if not declared_types.keys() & set(columns):
                raise
            optional_warnings.append(
                "DuckDB 未更新：部分数据无法转换为契约声明的列类型。"
                "请查看日志中的类型冲突，并核对原始记录与字段契约。"
            )
        else:
            files["duckdb"] = str(path)
        finally:
            connection.close()

    # 复用本函数已解析好的 evidence —— 否则 build_quality_report 会再 SELECT
    # 一遍 records 并再 json.loads 一遍（2 万条实测多付 1 次读库 + 1 次解析）。
    if materialize:
        quality_report = build_quality_report(
            config, state, run_id,
            parsed_evidence=parsed_evidence,
            parsed_data=parsed_data,
            record_total=record_count,
            output_dir=output,
        )
    elif record_count >= 5000:
        quality_report = build_quality_report(
            config, state, run_id,
            parsed_evidence=parsed_evidence, parsed_data=parsed_data,
            record_total=record_count, output_dir=output, streaming=True,
        )
    else:
        quality_report = build_quality_report(
            config, state, run_id,
            parsed_evidence=parsed_evidence, parsed_data=parsed_data,
            record_total=record_count, output_dir=output,
        )
    files["quality_report_json"] = quality_report["files"]["json"]
    files["quality_report_html"] = quality_report["files"]["html"]
    error_center = build_error_center(
        state, output, run_id, sanitize=lambda report: privacy.sanitize(report, counts=redactions),
    )
    files["error_center_json"] = error_center["files"]["json"]
    files["error_center_html"] = error_center["files"]["html"]
    artifact_integrity = privacy.sanitize(verify_artifacts(state, run_id, workspace=config.workspace), counts=redactions)
    integrity_path = output / "artifact_integrity.json"
    integrity_path.write_text(
        json.dumps(artifact_integrity, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    files["artifact_integrity"] = str(integrity_path)
    # EU AI Act Art. 53(1)(d) 训练内容公开摘要（默认关闭）。
    # 之所以能按 run 维度给出可验证的事实：内容侧走 `artifacts` 表 + 已有的
    # `verify_artifacts`（逐文件重算 sha256），来源侧走 `source_url` 实测域名摘要
    # 与模板元数据里人工声明的 `source_urls`/`license`/`verified_at`。
    # 取不到的字段一律写 GAP + 理由，绝不写空白（空白会被读成"无需申报"）。
    if outputs.get("ai_act_summary", False):
        from ..quality.training_content_summary import (
            build_training_content_summary,
            write_training_content_summary,
        )

        summary = build_training_content_summary(
            state,
            run_id,
            workspace=config.workspace,
            effective_config=dict(config.raw),
        )
        summary_path = output / "ai_act_training_summary.json"
        write_training_content_summary(summary, summary_path)
        files["ai_act_training_summary"] = str(summary_path)
    # W3.2（§5.2 #6）：**「访问 N 页却只交付 M 条」必须可见**。
    # 两个数字**无条件**写进摘要（低于阈值时用户也能自己判断）；比值异常时另加一条告警，
    # 免得"只采到一点点"被当成正常完成悄悄交付。
    # ★ 2026-12-03：被截断的单元格必须**告诉用户**。
    #
    #   `services/table_io` 的 CSV/XLSX 写入器两边都会数并要求告诉用户，
    #   而本文件是**主交付出口**（records.csv / responses.csv / errors.csv / record_quality.csv）。
    #   实测：40000 字符的值导出后变 32700，而 summary 里一个字都没说。
    #   那是「拿到一份被静默截断的数据」。
    # ★ 按格式分开报。同一条超长值在 CSV 与 XLSX 都被截，
    #   但它是**一个值**——报「2 个」会让人以为有两条坏数据（实测踩到）。
    if csv_truncated_cells:
        optional_warnings.append(
            f"导出的 CSV 有 {csv_truncated_cells} 个单元格超过应用字符上限"
            f"（{_MAX_CELL_CHARS} 字符），内容已截断。"
            "完整内容在 records.jsonl / 断点库里；需要完整值时请从那里取。"
        )
    if xlsx_truncated_cells:
        optional_warnings.append(
            f"导出的 XLSX 有 {xlsx_truncated_cells} 个单元格超过应用字符上限"
            f"（{_MAX_CELL_CHARS} 字符），内容已截断。"
            "完整内容在 records.jsonl / 断点库里。"
        )
    pages_visited = response_count
    records_delivered = len(labels)
    delivery: dict[str, Any] = {
        "pages_visited": pages_visited,
        "records_delivered": records_delivered,
        "records_per_page": (
            round(records_delivered / pages_visited, 4) if pages_visited else None
        ),
    }
    if pages_visited >= _PAGINATION_GAP_MIN_PAGES and records_delivered * 2 < pages_visited:
        delivery["pagination_gap_suspected"] = True
        optional_warnings.append(
            f"分页完整性可疑：访问 {pages_visited} 页只交付 {records_delivered} 条"
            f"（每页不足 0.5 条）。请检查：列表项选择器是否过窄、分页是否真的生效、"
            f"详情页解析是否失败。"
        )
    else:
        delivery["pagination_gap_suspected"] = False

    # 走查 R1.2：**「被页数预算截断」必须可见**。
    # 上面那条判据只覆盖「每页不足 0.5 条」，对"每页都有货、但页码没走完"完全不敏感 ——
    # 实测（0.13.0）某 50 页站点在 60 页预算下只交付 577/1000 条，而
    # pagination_gap_suspected=false、warnings=[]，用户无法从任何字段看出结果不完整。
    # 「还有多少待抓」这个数据其实早已存在（state.pending_count()，也被导成指标），
    # 只是没进交付摘要 —— 这里把它与配置预算一起写出来。
    bounds = _delivery_page_bounds(config, state, run_id, pages_visited)
    delivery["frontier_pending"] = bounds.pending
    source = config.section("source").get("sse_response_stream")
    if isinstance(source, dict) and "event_identity" in source:
        from .ordered_sse import nonretired_record_count

        delivery["cumulative_records"] = nonretired_record_count(state)
    else:
        delivery["cumulative_records"] = int(state.stats()["records"])
    delivery["budget_exhausted"] = bounds.exhausted
    delivery["page_budget_exhausted"] = bounds.page_cut
    delivery["effective_max_pages"] = bounds.max_pages
    delivery["submission_budget"] = bounds.submissions
    if bounds.browser_egress_budget_blocked:
        delivery["browser_egress_budget_blocked"] = True
    stream = _delivery_stream_bounds(state, run_id) if run_id is not None else None
    if stream is not None:
        # A queue with no pending URLs says nothing about completeness of a stream.
        delivery.update(stream)
        optional_warnings.append("流式结果仅包含本次观察窗口内的记录，不代表完整数据或可续传记录。")
    pending_label = f"仍有 {bounds.pending} 个 URL 待抓" if bounds.pending is not None else "待抓数未记录"
    if bounds.submissions is not None and bounds.submissions["truncated"]:
        optional_warnings.append(
            f"采集被主请求提交预算截断：已提交 {bounds.submissions['submitted']} 次（非实际外发数），{pending_label}。"
            "本次结果不完整，请核对 crawl.max_requests 及失败或拦截记录。"
        )
    if bounds.page_cut:
        budget_label = f"（本次生效的页数预算为 {bounds.max_pages}）" if bounds.max_pages is not None else ""
        optional_warnings.append(
            f"采集被页数预算截断{budget_label}：已访问 {pages_visited} 页，{pending_label}。本次结果不完整。"
            "如需继续，请核对本次 max_pages 参数或 crawl.max_pages 配置。"
        )

    preserved = [] if labels else _preserve_previous_delivery(final, output, files, run_id)
    if preserved:
        optional_warnings.append(
            "本次没有产生新记录，已把上一次的交付另存为 " + "、".join(preserved)
            + "（避免覆盖丢结果）。若要从断点库重新导出，请运行 omnicrawler export --config <配置>。"
        )
    names = [Path(name).relative_to(output) for name in files.values()]
    for mapping in (files, quality_report["files"], error_center["files"]):
        for key, value in mapping.items():
            mapping[key] = str(final / Path(value).relative_to(output))
    summary = {
        "project": config.project_name, "run_id": run_id, "exported_at": utcnow(),
        "records": len(labels), "responses": response_count,
        "errors": len(error_rows),
        "delivery": delivery,
        "files": files, "warnings": optional_warnings, "quality": quality_report,
        "column_path_overrides": column_path_overrides,
        "error_center": error_center,
        "artifact_integrity": artifact_integrity,
    }
    if privacy.enabled:
        summary["privacy"] = {"policy_sha256": privacy.fingerprint(), "counts": dict(redactions)}
    if fingerprints is not None:
        cutoff = DeliveryCutoff.for_run(state, run_id) if confirm is not None else None
        verify_records_jsonl(output / "records.jsonl", labels, fingerprints,
                             parsed_data, parsed_evidence, longest_jsonl_line,
                             cutoff.check if cutoff is not None else None)
        delivery["jsonl_readback"] = {"status": "matched", "records": len(labels)}
    if verify_csv:
        from .csv_readback import verify_records_csv

        cutoff = DeliveryCutoff.for_run(state, run_id) if confirm is not None else None
        verify_records_csv(output / "records.csv", labels, parsed_data, extract_fields,
                           cutoff.check if cutoff is not None else None)
        delivery["records_csv_readback"] = {"status": "matched", "records": len(labels)}
    if verify_xlsx:
        from .xlsx_readback import verify_records_xlsx

        cutoff = DeliveryCutoff.for_run(state, run_id) if confirm is not None else None
        verify_records_xlsx(output / "extraction_results.xlsx", labels, parsed_data, extract_fields,
                            cutoff.check if cutoff is not None else None)
        delivery["records_xlsx_readback"] = {"status": "matched", "records": len(labels)}
    if parquet_plan is not None:
        from .parquet_readback import verify_records_parquet

        cutoff = DeliveryCutoff.for_run(state, run_id) if confirm is not None else None
        verify_records_parquet(output / "records.parquet", parquet_plan,
                               cutoff.check if cutoff is not None else None)
        delivery["records_parquet_readback"] = {"status": "matched", "records": len(labels)}
    if verify_report:
        from .artifact_report_readback import verify_artifact_report

        cutoff = DeliveryCutoff.for_run(state, run_id) if confirm is not None else None
        verify_artifact_report(integrity_path, summary["artifact_integrity"], cutoff.check if cutoff is not None else None)
        delivery["artifact_report_readback"] = {"status": "matched", "scope": "report_only"}
    summary_path = output / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    files["summary"] = str(final / summary_path.name)
    _publish_delivery(final, output, [*(Path(name) for name in preserved), *names, Path(summary_path.name)],
                      confirm=(lambda: confirm(summary)) if confirm is not None else None,
                      cutoff=DeliveryCutoff.for_run(state, run_id) if confirm is not None else None)
    if spool_path is not None:
        spool_path.unlink(missing_ok=True)
    return summary


def register(registry) -> None:
    registry.register_exporter("default", export_all)
