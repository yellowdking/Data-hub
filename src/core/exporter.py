"""Excel (.xlsx), CSV (UTF-8-SIG), and TXT exporters for Data Hub.

Exports full/filtered database records, duplicate groups, or comparison results
with clean styling, auto-fitted column widths, neutral Chinese headers, formula
injection neutralization, Excel dimension/cell-length validation, atomic writes,
and friendly error messages when target files are locked by Excel/WPS.
"""

from __future__ import annotations

import csv
import errno
import os
import re
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .io_utils import sanitize_surrogates
from .models import (
    ChecklistEntry,
    CompareResult,
    DataRecord,
    DuplicateGroup,
    LibraryStats,
    ParseResult,
)

_OPENPYXL_CACHE: Optional[dict[str, Any]] = None


def _load_openpyxl_symbols() -> dict[str, Any]:
    global _OPENPYXL_CACHE
    if _OPENPYXL_CACHE is None:
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
            from openpyxl.utils import get_column_letter
        except ImportError as exc:  # pragma: no cover - surfaced with friendly ExportError
            raise ExportError("缺少 openpyxl 依赖，无法导出 Excel (.xlsx) 文件。") from exc
        _OPENPYXL_CACHE = {
            "Workbook": Workbook,
            "Alignment": Alignment,
            "Border": Border,
            "Font": Font,
            "PatternFill": PatternFill,
            "Side": Side,
            "get_column_letter": get_column_letter,
        }
    return _OPENPYXL_CACHE


def _create_workbook() -> Any:
    wb_cls = globals().get("Workbook") or _load_openpyxl_symbols()["Workbook"]
    return wb_cls()


def __getattr__(name: str) -> Any:
    if name in {
        "Workbook",
        "Alignment",
        "Border",
        "Font",
        "PatternFill",
        "Side",
        "get_column_letter",
    }:
        val = _load_openpyxl_symbols()[name]
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Excel OOXML hard limits.
EXCEL_MAX_ROWS = 1_048_576
EXCEL_MAX_COLS = 16_384
EXCEL_MAX_CELL_CHARS = 32_767

# XML 1.0 forbids NUL, C0 controls (except TAB/LF/CR), and U+FFFE/U+FFFF.
_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")

# Characters that trigger formula / DDE execution in spreadsheet applications.
_FORMULA_TRIGGER_CHARS = ("=", "+", "-", "@", "\t", "\r")
_PURE_SIGNED_NUMBER_RE = re.compile(r"^[+-]\d+(?:\.\d+)?$")


def sanitize_xml_text(value: object) -> str:
    """Convert any value to an XML 1.0-safe string for openpyxl and python-docx."""
    if value is None:
        return ""
    return _ILLEGAL_XML_RE.sub("", sanitize_surrogates(str(value)))


def _is_formula_payload(text: str) -> bool:
    """Return True if ``text`` could trigger spreadsheet formula/DDE evaluation."""
    if not text:
        return False
    if text[0] in ("\t", "\r"):
        return True
    stripped = text.lstrip(" \t\r\n")
    if not stripped:
        return False
    if stripped[0] in ("=", "+", "-", "@"):
        return not _PURE_SIGNED_NUMBER_RE.match(stripped)
    return False


def neutralize_formula_text(text: str) -> str:
    """Neutralize spreadsheet formula/DDE injection payloads with a leading apostrophe.

    Pure signed numeric strings (e.g. ``"-123.45"``, ``"+12"``) are preserved as-is.
    """
    if _is_formula_payload(text):
        return "'" + text
    return text


def _sanitize_excel_value(
    value: object,
    *,
    escape_formulas: bool = True,
) -> object:
    """Sanitize a cell value for safe writing into an Excel (.xlsx) worksheet."""
    if not isinstance(value, str):
        return value
    cleaned = _ILLEGAL_XML_RE.sub("", sanitize_surrogates(value))
    if escape_formulas:
        cleaned = neutralize_formula_text(cleaned)
    if len(cleaned) > EXCEL_MAX_CELL_CHARS:
        cleaned = cleaned[: EXCEL_MAX_CELL_CHARS - 3] + "..."
    return cleaned


def _sanitize_csv_value(
    value: object,
    *,
    escape_formulas: bool = True,
) -> object:
    """Sanitize a cell value for safe single-line UTF-8-SIG CSV export."""
    if value is None:
        return ""
    if not isinstance(value, str):
        return value
    cleaned = _ILLEGAL_XML_RE.sub("", sanitize_surrogates(value))
    had_dangerous_prefix = _is_formula_payload(cleaned)
    cleaned = cleaned.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    if escape_formulas and (had_dangerous_prefix or _is_formula_payload(cleaned)):
        cleaned = "'" + cleaned
    return cleaned


class ExportError(Exception):
    """User-friendly export failure exception (e.g. locked target file or invalid path)."""


_HEADER_FILL_HEX = "1F4E78"
_ZEBRA_FILL_HEX = "F4F7FA"
_DUP_HIGHLIGHT_HEX = "FFF3CD"
_MATCHED_FILL_HEX = "E8F5E9"
_MISSING_FILL_HEX = "FDECEC"
_BORDER_COLOR_HEX = "D9E1E8"


def _is_locked_os_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    return (
        isinstance(exc, PermissionError)
        or exc.errno in (errno.EACCES, errno.EPERM, errno.EBUSY)
        or winerror in (5, 32, 33)
    )


def _format_file_error(path: Path, exc: OSError) -> ExportError:
    if path.exists() and path.is_dir():
        return ExportError(
            f"无法写入「{path.name or path}」：目标路径是文件夹而非文件，请重新选择文件名。"
        )
    if _is_locked_os_error(exc):
        return ExportError(
            f"无法写入文件「{path.name}」：该文件可能正被 Excel、WPS 或其他程序占用，请关闭后重试。"
        )
    return ExportError(f"导出文件「{path.name}」失败：{exc}")


def _check_target_writable(target: Path) -> None:
    """Validate parent directory and fail fast if target is a directory or locked file."""
    if target.exists() and target.is_dir():
        raise ExportError(
            f"无法写入「{target.name or target}」：目标路径是文件夹而非文件，请重新选择文件名。"
        )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ExportError(f"无法创建导出目录「{target.parent}」：{exc}") from exc

    if target.exists():
        if target.is_dir():
            raise ExportError(
                f"无法写入「{target.name or target}」：目标路径是文件夹而非文件，请重新选择文件名。"
            )
        try:
            with open(target, "r+b"):
                pass
        except OSError as exc:
            raise _format_file_error(target, exc) from exc


def _atomic_write_file(
    target: Path,
    write_fn: Callable[[Path], None],
    *,
    tmp_suffix: str = ".tmp",
) -> Path:
    """Write output to a unique sibling temp file and atomically replace ``target``.

    Cleans up the temp file in ``finally`` on *any* exception (not only ``OSError``).
    """
    _check_target_writable(target)
    token = uuid.uuid4().hex[:8]
    tmp_path = target.with_name(f".{target.stem}.{os.getpid()}.{token}{tmp_suffix}")
    replaced = False
    try:
        write_fn(tmp_path)
        os.replace(tmp_path, target)
        replaced = True
    except ExportError:
        raise
    except OSError as exc:
        raise _format_file_error(target, exc) from exc
    finally:
        if not replaced and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return target


def _display_width(value: object) -> int:
    """Estimate visual character width (counting CJK wide characters as 2)."""
    text = str(value if value is not None else "")
    max_line = 0
    for line in text.splitlines() or [""]:
        width = 0
        for ch in line:
            width += 2 if ord(ch) > 127 else 1
        if width > max_line:
            max_line = width
    return max_line


def _require_openpyxl() -> None:
    _load_openpyxl_symbols()


def _check_cancelled(cancel_check: Optional[Callable[[], bool]]) -> None:
    if cancel_check and cancel_check():
        raise ExportError("导出已取消。")


def _write_styled_sheet(
    ws: Any,
    headers: Sequence[str],
    rows: Sequence[Sequence[object]],
    *,
    highlight_row_indices: Optional[set[int]] = None,
    row_fill_overrides: Optional[Dict[int, str]] = None,
    escape_formulas: bool = True,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> None:
    """Populate and style an openpyxl worksheet cleanly with safety & dimension guards."""
    has_headers = bool(headers)
    max_row_cols = max((len(r) for r in rows), default=0)
    col_count = max(len(headers), max_row_cols)
    total_rows = len(rows) + (1 if has_headers else 0)

    if total_rows > EXCEL_MAX_ROWS:
        raise ExportError(
            f"导出数据共 {total_rows:,} 行，超出 Excel 单工作表最大行数限制（{EXCEL_MAX_ROWS:,} 行），"
            "请改用 CSV 格式或分批导出。"
        )
    if col_count > EXCEL_MAX_COLS:
        raise ExportError(
            f"导出数据共 {col_count:,} 列，超出 Excel 单工作表最大列数限制（{EXCEL_MAX_COLS:,} 列），"
            "请删减列后重试。"
        )

    syms = _load_openpyxl_symbols()
    Alignment = syms["Alignment"]
    Border = syms["Border"]
    Font = syms["Font"]
    PatternFill = syms["PatternFill"]
    Side = syms["Side"]
    get_column_letter = syms["get_column_letter"]

    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei", size=10, color="1E293B")
    header_fill = PatternFill(
        start_color=_HEADER_FILL_HEX, end_color=_HEADER_FILL_HEX, fill_type="solid"
    )
    zebra_fill = PatternFill(
        start_color=_ZEBRA_FILL_HEX, end_color=_ZEBRA_FILL_HEX, fill_type="solid"
    )
    highlight_fill = PatternFill(
        start_color=_DUP_HIGHLIGHT_HEX, end_color=_DUP_HIGHLIGHT_HEX, fill_type="solid"
    )
    override_fills: Dict[str, Any] = {}
    thin_side = Side(border_style="thin", color=_BORDER_COLOR_HEX)
    cell_border = Border(
        left=thin_side, right=thin_side, top=thin_side, bottom=thin_side
    )
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    body_align = Alignment(horizontal="left", vertical="center")

    col_widths = [0] * col_count

    if has_headers:
        safe_headers = [
            _sanitize_excel_value(h, escape_formulas=escape_formulas) for h in headers
        ]
        ws.append(safe_headers)
        for col_idx, h_val in enumerate(safe_headers, start=1):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align
            cell.border = cell_border
            col_widths[col_idx - 1] = _display_width(h_val)
        ws.row_dimensions[1].height = 24

    start_row = 2 if has_headers else 1
    total_data_rows = len(rows)

    for data_idx, row_values in enumerate(rows):
        if data_idx % 200 == 0:
            _check_cancelled(cancel_check)
            if progress_callback and total_data_rows > 0:
                progress_callback(data_idx, total_data_rows)

        row_idx = start_row + data_idx
        safe_row = [
            _sanitize_excel_value(v, escape_formulas=escape_formulas)
            for v in row_values
        ]
        ws.append(safe_row)
        override_hex = row_fill_overrides.get(data_idx) if row_fill_overrides else None
        row_override_fill = None
        if override_hex:
            row_override_fill = override_fills.get(override_hex)
            if row_override_fill is None:
                row_override_fill = PatternFill(
                    start_color=override_hex, end_color=override_hex, fill_type="solid"
                )
                override_fills[override_hex] = row_override_fill
        is_highlighted = bool(highlight_row_indices and data_idx in highlight_row_indices)
        is_zebra = (data_idx % 2) == 1
        for col_idx, val in enumerate(safe_row, start=1):
            cell = ws.cell(row=row_idx, column=col_idx)
            if isinstance(val, str) and cell.data_type == "f":
                cell.data_type = "s"
            cell.font = body_font
            cell.alignment = body_align
            cell.border = cell_border
            if row_override_fill is not None:
                cell.fill = row_override_fill
            elif is_highlighted:
                cell.fill = highlight_fill
            elif is_zebra:
                cell.fill = zebra_fill
            w = _display_width(val)
            if col_idx - 1 < len(col_widths) and w > col_widths[col_idx - 1]:
                col_widths[col_idx - 1] = w
        ws.row_dimensions[row_idx].height = 20

    _check_cancelled(cancel_check)
    if progress_callback and total_data_rows > 0:
        progress_callback(total_data_rows, total_data_rows)

    for col_idx, raw_width in enumerate(col_widths, start=1):
        clamped = max(10, min(60, raw_width + 4))
        ws.column_dimensions[get_column_letter(col_idx)].width = clamped

    if has_headers:
        ws.freeze_panes = "A2"
        last_col = get_column_letter(col_count)
        last_row = max(1, len(rows) + 1)
        ws.auto_filter.ref = f"A1:{last_col}{last_row}"


def _save_workbook_safely(wb: Any, output_path: Path) -> Path:
    return _atomic_write_file(
        output_path,
        lambda tmp_path: wb.save(str(tmp_path)),
        tmp_suffix=".tmp.xlsx",
    )


def _write_text_safely(output_path: Path, content: str, *, encoding: str = "utf-8") -> Path:
    safe_content = sanitize_surrogates(content)
    return _atomic_write_file(
        output_path,
        lambda tmp_path: tmp_path.write_text(safe_content, encoding=encoding),
        tmp_suffix=".tmp",
    )


def _write_csv_safely(
    output_path: Path,
    headers: Sequence[str],
    rows: Sequence[Sequence[object]],
    *,
    escape_formulas: bool = True,
) -> Path:
    def _write(tmp_path: Path) -> None:
        with open(tmp_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            if headers:
                writer.writerow(
                    [_sanitize_csv_value(h, escape_formulas=escape_formulas) for h in headers]
                )
            for row in rows:
                writer.writerow(
                    [_sanitize_csv_value(v, escape_formulas=escape_formulas) for v in row]
                )

    return _atomic_write_file(output_path, _write, tmp_suffix=".tmp.csv")


# ----------------------------------------------------------------------
# Record rows helper
# ----------------------------------------------------------------------

RECORD_EXPORT_HEADERS: List[str] = [
    "标准编码",
    "前缀分类",
    "数字编号",
    "重复次数",
    "分集",
    "标签",
    "原始文件名",
    "完整路径",
    "来源",
    "来源类型",
    "识别规则",
    "置信度",
    "录入时间",
    "备注",
]


def _build_record_rows(
    records: Sequence[DataRecord],
    code_counts: Optional[Dict[str, int]] = None,
) -> Tuple[List[List[object]], set[int]]:
    counts = code_counts
    if counts is None:
        counts = {}
        for r in records:
            if r.canonical_code:
                counts[r.canonical_code] = counts.get(r.canonical_code, 0) + 1

    rows: List[List[object]] = []
    dup_indices: set[int] = set()
    for idx, rec in enumerate(records):
        cnt = counts.get(rec.canonical_code, 1)
        if cnt > 1:
            dup_indices.add(idx)
        rows.append(
            [
                rec.canonical_code,
                rec.prefix,
                rec.number,
                cnt,
                rec.part,
                rec.tags_str,
                rec.file_name or rec.raw_text,
                rec.full_path,
                rec.source_name,
                rec.source_type,
                rec.matched_rule,
                round(float(rec.confidence), 2),
                rec.created_at,
                rec.note,
            ]
        )
    return rows, dup_indices


# ----------------------------------------------------------------------
# Public export functions
# ----------------------------------------------------------------------


def export_records_excel(
    records: Sequence[DataRecord],
    output_path: str | Path,
    *,
    code_counts: Optional[Dict[str, int]] = None,
    stats: Optional[LibraryStats] = None,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Path:
    """Export full or filtered ``DataRecord`` items to a styled ``.xlsx`` workbook."""
    _require_openpyxl()
    target = Path(output_path)
    _check_target_writable(target)

    wb = _create_workbook()
    ws = wb.active
    ws.title = "数据清单"

    rows, dup_indices = _build_record_rows(records, code_counts=code_counts)
    _write_styled_sheet(
        ws,
        RECORD_EXPORT_HEADERS,
        rows,
        highlight_row_indices=dup_indices,
        progress_callback=progress_callback,
        cancel_check=cancel_check,
    )

    if stats is not None:
        ws_stats = wb.create_sheet("汇总统计")
        summary_rows = [
            ["总记录数", stats.total_records],
            ["唯一编码数", stats.unique_codes],
            ["重复分组数", stats.duplicate_groups],
            ["冗余重复记录数", stats.duplicate_records],
            ["疑似分集分组数", stats.possible_multipart_groups],
        ]
        _write_styled_sheet(ws_stats, ["统计指标", "数值"], summary_rows)

    return _save_workbook_safely(wb, target)


def export_records_csv(
    records: Sequence[DataRecord],
    output_path: str | Path,
    *,
    code_counts: Optional[Dict[str, int]] = None,
) -> Path:
    """Export ``DataRecord`` items to UTF-8-SIG ``.csv`` (Excel-friendly)."""
    target = Path(output_path)
    _check_target_writable(target)
    rows, _ = _build_record_rows(records, code_counts=code_counts)
    return _write_csv_safely(target, RECORD_EXPORT_HEADERS, rows)


def export_codes_txt(
    items: Iterable[DataRecord | ParseResult | ChecklistEntry | str],
    output_path: str | Path,
    *,
    unique: bool = True,
    sort_codes: bool = True,
    uppercase: bool = True,
) -> Path:
    """Export canonical codes (or exact lines) to a plain UTF-8 ``.txt`` file (one per line)."""
    target = Path(output_path)
    _check_target_writable(target)

    codes: List[str] = []
    seen = set()

    for item in items:
        if isinstance(item, str):
            raw_val = item
        else:
            raw_val = item.canonical_code
        code = sanitize_xml_text(raw_val).replace("\r", " ").replace("\n", " ").strip()
        if uppercase:
            code = code.upper()
        if not code:
            continue
        if unique:
            dedup_key = code.upper() if uppercase else code
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
        codes.append(code)

    if sort_codes:
        codes.sort()

    content = "\n".join(codes) + ("\n" if codes else "")
    return _write_text_safely(target, content, encoding="utf-8")


def export_duplicate_groups_excel(
    groups: Sequence[DuplicateGroup],
    output_path: str | Path,
    *,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Path:
    """Export duplicate groups to a two-sheet styled ``.xlsx`` workbook."""
    _require_openpyxl()
    target = Path(output_path)
    _check_target_writable(target)

    wb = _create_workbook()

    ws_detail = wb.active
    ws_detail.title = "重复项明细"
    detail_headers = [
        "标准编码",
        "重复次数",
        "疑似分集",
        "前缀分类",
        "数字编号",
        "分集",
        "标签",
        "原始文件名",
        "完整路径",
        "来源",
        "录入时间",
        "备注",
    ]
    detail_rows: List[List[object]] = []
    summary_rows: List[List[object]] = []
    multipart_indices: set[int] = set()

    for group in groups:
        _check_cancelled(cancel_check)
        mp_label = "是" if group.is_possible_multipart else "否"
        summary_rows.append(
            [
                group.canonical_code,
                group.count,
                mp_label,
                ", ".join(sorted({r.part for r in group.records if r.part})),
                ", ".join(sorted({r.source_name for r in group.records if r.source_name})),
            ]
        )
        for rec in group.records:
            if group.is_possible_multipart:
                multipart_indices.add(len(detail_rows))
            detail_rows.append(
                [
                    group.canonical_code,
                    group.count,
                    mp_label,
                    rec.prefix,
                    rec.number,
                    rec.part,
                    rec.tags_str,
                    rec.file_name or rec.raw_text,
                    rec.full_path,
                    rec.source_name,
                    rec.created_at,
                    rec.note,
                ]
            )

    _write_styled_sheet(
        ws_detail,
        detail_headers,
        detail_rows,
        highlight_row_indices=multipart_indices,
        progress_callback=progress_callback,
        cancel_check=cancel_check,
    )

    ws_summary = wb.create_sheet("重复分组汇总")
    _write_styled_sheet(
        ws_summary,
        ["标准编码", "重复次数", "疑似分集", "包含分集", "涉及来源"],
        summary_rows,
        cancel_check=cancel_check,
    )

    return _save_workbook_safely(wb, target)


def export_duplicate_groups_csv(
    groups: Sequence[DuplicateGroup],
    output_path: str | Path,
) -> Path:
    """Export duplicate groups to a UTF-8-SIG ``.csv`` file."""
    target = Path(output_path)
    _check_target_writable(target)
    headers = [
        "标准编码",
        "重复次数",
        "疑似分集",
        "分集",
        "标签",
        "原始文件名",
        "完整路径",
        "来源",
        "录入时间",
    ]
    rows: List[List[object]] = []
    for group in groups:
        mp_label = "是" if group.is_possible_multipart else "否"
        for rec in group.records:
            rows.append(
                [
                    group.canonical_code,
                    group.count,
                    mp_label,
                    rec.part,
                    rec.tags_str,
                    rec.file_name or rec.raw_text,
                    rec.full_path,
                    rec.source_name,
                    rec.created_at,
                ]
            )
    return _write_csv_safely(target, headers, rows)


def _parse_result_row(item: ParseResult, source_label: str = "") -> List[object]:
    return [
        item.canonical_code,
        item.prefix,
        item.number,
        item.part,
        item.tags_str,
        item.file_name or item.raw_text,
        item.full_path,
        source_label or item.source_name,
        item.matched_rule,
        item.raw_text,
    ]


_PARSE_HEADERS = [
    "标准编码",
    "前缀分类",
    "数字编号",
    "分集",
    "标签",
    "原始文件名",
    "完整路径",
    "来源",
    "识别规则",
    "原始文本",
]


def _resolve_ab_checklist(result: CompareResult) -> List[ChecklistEntry]:
    """Return ``result.target_checklist`` or synthesize a compatible checklist for manual results."""
    if result.target_checklist:
        return list(result.target_checklist)

    a_by_code: Dict[str, List[ParseResult]] = {}
    for item in result.intersection_a:
        code = item.canonical_code.strip().upper()
        if code:
            a_by_code.setdefault(code, []).append(item)

    entries: List[ChecklistEntry] = []
    seen: set[str] = set()
    order_idx = 0
    for item in (*result.intersection_b, *result.only_in_b):
        code = item.canonical_code.strip().upper()
        if not code or code in seen:
            continue
        seen.add(code)
        order_idx += 1
        matched_a = a_by_code.get(code, [])
        if matched_a:
            names = list(dict.fromkeys((i.file_name or i.raw_text or code) for i in matched_a))
            tags = ",".join(dict.fromkeys(t for i in matched_a for t in i.tags if t))
            entries.append(
                ChecklistEntry(
                    order_index=order_idx,
                    canonical_code=code,
                    status="matched",
                    target_text=item.raw_text or item.file_name or code,
                    target_item=item,
                    matched_a_count=len(matched_a),
                    matched_a_names=names,
                    matched_a_tags=tags,
                    matched_a_items=list(matched_a),
                )
            )
        else:
            entries.append(
                ChecklistEntry(
                    order_index=order_idx,
                    canonical_code=code,
                    status="missing",
                    target_text=item.raw_text or item.file_name or code,
                    target_item=item,
                )
            )
    return entries


def _checklist_status_label(status: str) -> str:
    if status == "matched":
        return "已包含"
    if status == "missing":
        return "缺失"
    return "未识别"


def export_compare_result_excel(
    result: CompareResult,
    output_path: str | Path,
    *,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Path:
    """Export a DB comparison or 5-sheet A-vs-B coverage comparison report to styled ``.xlsx``."""
    _require_openpyxl()
    target = Path(output_path)
    _check_target_writable(target)

    wb = _create_workbook()

    if result.mode == "ab":
        checklist = _resolve_ab_checklist(result)
        unique_a = result.unique_a_count or len(
            {
                i.canonical_code.strip().upper()
                for i in (*result.intersection_a, *result.only_in_a)
                if i.canonical_code.strip()
            }
        )
        unique_b = result.unique_b_count or sum(
            1 for e in checklist if e.status in {"matched", "missing"}
        )
        hit_b = (
            result.hit_b_count
            if result.target_checklist
            else sum(1 for e in checklist if e.status == "matched")
        )
        missing_b = (
            result.missing_b_count
            if result.target_checklist
            else sum(1 for e in checklist if e.status == "missing")
        )
        coverage_pct = (100.0 * hit_b / unique_b) if unique_b > 0 else 0.0
        if unique_b == 0:
            verdict = "目标清单为空"
        elif missing_b == 0:
            verdict = "已全部包含（100% 覆盖，无缺失）"
        else:
            verdict = f"部分覆盖（已包含 {hit_b}/{unique_b}，缺失 {missing_b} 项）"

        mode_label = "智能编码比对" if result.match_mode == "smart_code" else "精确文本行比对"

        # Sheet 1: 覆盖率总览
        ws_overview = wb.active
        ws_overview.title = "覆盖率总览"
        _write_styled_sheet(
            ws_overview,
            ["统计指标", "数值"],
            [
                ["比对模式", mode_label],
                ["基准清单 A", result.source_a_name or "基准清单A"],
                ["目标清单 B", result.source_b_name or "目标清单B"],
                ["基准 A 唯一项数", unique_a],
                ["目标 B 唯一项数", unique_b],
                ["已包含数量 (A∩B)", hit_b],
                ["缺失数量 (仅目标B有)", missing_b],
                ["仅基准 A 独有条目数", len(result.only_in_a)],
                ["目标覆盖率", f"{coverage_pct:.2f}%"],
                ["覆盖结论", verdict],
                ["基准 A 未识别数", len(result.unrecognized_a)],
                ["目标 B 未识别数", len(result.unrecognized_b)],
            ],
            cancel_check=cancel_check,
        )

        # Sheet 2: 目标清单逐条核对
        ws_checklist = wb.create_sheet("目标清单逐条核对")
        checklist_rows: List[List[object]] = []
        checklist_fills: Dict[int, str] = {}
        missing_rows: List[List[object]] = []
        matched_rows_ab: List[List[object]] = []

        for idx, entry in enumerate(checklist):
            names_str = " | ".join(entry.matched_a_names)
            checklist_rows.append(
                [
                    entry.order_index,
                    _checklist_status_label(entry.status),
                    entry.canonical_code,
                    entry.target_text,
                    entry.matched_a_count,
                    names_str,
                    entry.matched_a_tags,
                ]
            )
            if entry.status == "matched":
                checklist_fills[idx] = _MATCHED_FILL_HEX
                matched_rows_ab.append(
                    [
                        entry.canonical_code,
                        entry.target_text,
                        entry.matched_a_count,
                        names_str,
                        entry.matched_a_tags,
                    ]
                )
            elif entry.status == "missing":
                checklist_fills[idx] = _MISSING_FILL_HEX
                src_label = (
                    entry.target_item.source_name
                    if entry.target_item and entry.target_item.source_name
                    else (result.source_b_name or "目标清单B")
                )
                missing_rows.append(
                    [
                        entry.order_index,
                        entry.canonical_code,
                        entry.target_text,
                        src_label,
                    ]
                )

        _write_styled_sheet(
            ws_checklist,
            [
                "序号",
                "状态",
                "标准编码",
                "目标原始文本",
                "基准A命中数",
                "基准A匹配文件名",
                "基准A标签",
            ],
            checklist_rows,
            row_fill_overrides=checklist_fills,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
        )

        # Sheet 3: 缺失清单(仅目标B有)
        ws_missing = wb.create_sheet("缺失清单(仅目标B有)")
        _write_styled_sheet(
            ws_missing,
            ["序号", "标准编码", "目标原始文本", "来源"],
            missing_rows,
            cancel_check=cancel_check,
        )

        # Sheet 4: 已包含对照(A∩B)
        ws_matched_ab = wb.create_sheet("已包含对照(A∩B)")
        _write_styled_sheet(
            ws_matched_ab,
            ["标准编码", "目标原始文本", "基准A命中数", "基准A文件名", "基准A标签"],
            matched_rows_ab,
            cancel_check=cancel_check,
        )

        # Sheet 5: 仅基准A独有
        ws_only_a = wb.create_sheet("仅基准A独有")
        _write_styled_sheet(
            ws_only_a,
            _PARSE_HEADERS,
            [_parse_result_row(i, result.source_a_name) for i in result.only_in_a],
            cancel_check=cancel_check,
        )
    else:
        ws_matched = wb.active
        ws_matched.title = "库内已存在"
        matched_rows: List[List[object]] = []
        for item, db_recs in result.matched_in_db:
            matched_rows.append(
                [
                    item.canonical_code,
                    item.part,
                    item.tags_str,
                    item.file_name or item.raw_text,
                    len(db_recs),
                    " | ".join((r.file_name or r.raw_text) for r in db_recs),
                    " | ".join(sorted({r.source_name for r in db_recs if r.source_name})),
                ]
            )
        _write_styled_sheet(
            ws_matched,
            [
                "标准编码",
                "待查分集",
                "待查标签",
                "待查原始文件名",
                "库内匹配数",
                "库内已有文件名",
                "库内来源",
            ],
            matched_rows,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
        )

        ws_new = wb.create_sheet("未找到(新数据)")
        _write_styled_sheet(
            ws_new,
            _PARSE_HEADERS,
            [_parse_result_row(i, result.source_a_name) for i in result.not_in_db],
            cancel_check=cancel_check,
        )

        ws_unrec = wb.create_sheet("未识别")
        _write_styled_sheet(
            ws_unrec,
            ["行号", "原始文本", "文件名", "说明"],
            [
                [i.line_number, i.raw_text, i.file_name, i.note]
                for i in result.unrecognized_a
            ],
            cancel_check=cancel_check,
        )

        ws_sum = wb.create_sheet("比对汇总")
        _write_styled_sheet(
            ws_sum,
            ["统计项", "数值"],
            [
                ["比对来源", result.source_a_name or "快速比对"],
                ["库内已存在数", len(result.matched_in_db)],
                ["未找到(新数据)数", len(result.not_in_db)],
                ["未识别数", len(result.unrecognized_a)],
            ],
            cancel_check=cancel_check,
        )

    return _save_workbook_safely(wb, target)


def export_compare_result_csv(
    result: CompareResult,
    output_path: str | Path,
) -> Path:
    """Export comparison results to a flat UTF-8-SIG ``.csv`` file."""
    target = Path(output_path)
    _check_target_writable(target)
    headers = ["分类", "标准编码", "分集", "标签", "原始文件名", "来源", "备注"]
    rows: List[List[object]] = []

    if result.mode == "ab":
        for item in result.intersection_a:
            rows.append(
                [
                    "交集(A)",
                    item.canonical_code,
                    item.part,
                    item.tags_str,
                    item.file_name or item.raw_text,
                    result.source_a_name or item.source_name,
                    "",
                ]
            )
        for item in result.intersection_b:
            rows.append(
                [
                    "交集(B)",
                    item.canonical_code,
                    item.part,
                    item.tags_str,
                    item.file_name or item.raw_text,
                    result.source_b_name or item.source_name,
                    "",
                ]
            )
        for item in result.only_in_a:
            rows.append(
                [
                    "仅A有",
                    item.canonical_code,
                    item.part,
                    item.tags_str,
                    item.file_name or item.raw_text,
                    result.source_a_name or item.source_name,
                    "",
                ]
            )
        for item in result.only_in_b:
            rows.append(
                [
                    "仅B有",
                    item.canonical_code,
                    item.part,
                    item.tags_str,
                    item.file_name or item.raw_text,
                    result.source_b_name or item.source_name,
                    "",
                ]
            )
        for item in result.unrecognized_a:
            rows.append(
                ["未识别(A)", "", "", "", item.raw_text, result.source_a_name, item.note]
            )
        for item in result.unrecognized_b:
            rows.append(
                ["未识别(B)", "", "", "", item.raw_text, result.source_b_name, item.note]
            )
    else:
        for item, db_recs in result.matched_in_db:
            rows.append(
                [
                    "库内已存在",
                    item.canonical_code,
                    item.part,
                    item.tags_str,
                    item.file_name or item.raw_text,
                    result.source_a_name or item.source_name,
                    f"库内匹配 {len(db_recs)} 条",
                ]
            )
        for item in result.not_in_db:
            rows.append(
                [
                    "未找到(新数据)",
                    item.canonical_code,
                    item.part,
                    item.tags_str,
                    item.file_name or item.raw_text,
                    result.source_a_name or item.source_name,
                    "",
                ]
            )
        for item in result.unrecognized_a:
            rows.append(
                ["未识别", "", "", "", item.raw_text, result.source_a_name, item.note]
            )

    return _write_csv_safely(target, headers, rows)


def export_checklist_csv(
    entries: Sequence[ChecklistEntry],
    output_path: str | Path,
    *,
    only_missing: bool = False,
    source_b_name: str = "",
) -> Path:
    """Export target checklist entries (all or missing-only) to a UTF-8-SIG ``.csv`` file."""
    target = Path(output_path)
    _check_target_writable(target)

    if only_missing:
        headers = ["序号", "标准编码", "目标原始文本", "来源"]
        rows: List[List[object]] = []
        for entry in entries:
            if entry.status != "missing":
                continue
            src = (
                entry.target_item.source_name
                if entry.target_item and entry.target_item.source_name
                else (source_b_name or "目标清单B")
            )
            rows.append([entry.order_index, entry.canonical_code, entry.target_text, src])
        return _write_csv_safely(target, headers, rows)

    headers = [
        "序号",
        "状态",
        "标准编码",
        "目标原始文本",
        "基准A命中数",
        "基准A匹配文件名",
        "基准A标签",
    ]
    rows = [
        [
            entry.order_index,
            _checklist_status_label(entry.status),
            entry.canonical_code,
            entry.target_text,
            entry.matched_a_count,
            " | ".join(entry.matched_a_names),
            entry.matched_a_tags,
        ]
        for entry in entries
    ]
    return _write_csv_safely(target, headers, rows)
