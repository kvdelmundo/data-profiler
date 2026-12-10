"""Writes one profiling workbook per system: Summary, one tab per object,
Excluded fields, and Run info."""
from __future__ import annotations

import re
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .model import ObjectResult

HDR_FILL = PatternFill("solid", fgColor="1F3864")
HDR_FONT = Font(bold=True, color="FFFFFF")
SEC_FONT = Font(bold=True, size=12, color="1F3864")
TITLE_FONT = Font(bold=True, size=14)
LABEL_FONT = Font(bold=True)
INPUT_FILL = PatternFill("solid", fgColor="FFF2CC")   # cells people are expected to fill in
FLAG_FILL = PatternFill("solid", fgColor="FCE4D6")
STATUS_FILL = {"Profiled": "E2EFDA", "Deferred": "FFF2CC", "Failed": "F8CBAD", "Not run": "EDEDED"}
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
WRAP = Alignment(wrap_text=True, vertical="top")
TOP = Alignment(vertical="top")

PCT_COLS = {"% Null", "% Populated", "% Distinct", "% of populated", "% of records", "Cumulative %",
            "Modified in last 12 months"}
INT_COLS = {"Row count", "Null count", "Blank (whitespace) count", "Populated count", "Distinct count",
            "Min length", "Max length", "Pattern count", "Count", "Records",
            "Picklist values defined", "Picklist values used", "Rows in export", "Count-query result",
            "UI count", "Fields profiled", "Fields excluded", "Fields flagged"}
WIDE = {"Top values": 48, "Top patterns": 34, "Flags": 42, "Defined but unused": 28,
        "Used but not defined": 28, "Field": 28, "Label": 24, "Value": 36, "Reason": 50,
        "Notes": 60, "Export files": 50}


def _sheet_name(name: str, used: set[str]) -> str:
    base = re.sub(r"[\[\]:*?/\\]", "_", name)[:31] or "Object"
    cand, i = base, 2
    while cand.lower() in used or cand.lower() in ("summary", "excluded fields", "run info"):
        suffix = f"~{i}"
        cand, i = base[: 31 - len(suffix)] + suffix, i + 1
    used.add(cand.lower())
    return cand


def _table(ws, top_row: int, columns: list[str], rows: list[dict], first_col: int = 1) -> int:
    """Write a header + rows. Returns the next free row."""
    for j, c in enumerate(columns):
        cell = ws.cell(row=top_row, column=first_col + j, value=c)
        cell.fill, cell.font, cell.border = HDR_FILL, HDR_FONT, BORDER
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    r = top_row
    for r_i, row in enumerate(rows, start=top_row + 1):
        r = r_i
        for j, c in enumerate(columns):
            v = row.get(c)
            cell = ws.cell(row=r, column=first_col + j, value=v)
            cell.border = BORDER
            cell.alignment = WRAP if isinstance(v, str) and ("\n" in v or len(v) > 40) else TOP
            if c in PCT_COLS:
                cell.number_format = "0.0%"
            elif c in INT_COLS:
                cell.number_format = "#,##0"
            if c == "Flags" and v:
                cell.fill = FLAG_FILL
    return (r if rows else top_row) + 1


def _widths(ws, columns: list[str], first_col: int = 1, default: int = 14):
    for j, c in enumerate(columns):
        letter = get_column_letter(first_col + j)
        ws.column_dimensions[letter].width = max(ws.column_dimensions[letter].width or 0,
                                                 WIDE.get(c, max(default, min(len(c) + 2, 24))))


FIELD_COLS = ["Field", "Label", "Type", "Row count", "Null count", "% Null", "Blank (whitespace) count",
              "Populated count", "% Populated", "Distinct count", "% Distinct", "Min", "Max",
              "Min length", "Max length", "Date min", "Date max", "Pattern count", "Top patterns",
              "Top values", "Picklist values defined", "Picklist values used", "Defined but unused",
              "Used but not defined", "Flags"]
PICK_COLS = ["Field", "Value", "Defined", "Active", "Count", "% of populated"]
LM_COLS = ["Period", "Records", "% of records", "Cumulative %"]


def _object_tab(ws, res: ObjectResult):
    ws["A1"] = f"{res.system} · {res.object}"
    ws["A1"].font = TITLE_FONT
    info = [
        ("Status", res.status),
        ("Rows in export (profiled)", res.profiled_rows),
        ("Count-query result", res.source_count),
        ("UI count", res.ui_count),
        ("Last-modified field", res.last_modified_field or "(none found)"),
        ("Fields profiled / excluded", f"{len(res.fields)} / {len([e for e in res.excluded if 'not found' not in e.reason])}"),
        ("Query file", res.query_file),
        ("Notes", "\n".join(res.warnings) if res.warnings else ""),
    ]
    for i, (k, v) in enumerate(info, start=2):
        ws.cell(row=i, column=1, value=k).font = LABEL_FONT
        c = ws.cell(row=i, column=2, value=v)
        if isinstance(v, int):
            c.number_format = "#,##0"
        if k == "Notes":
            ws.merge_cells(start_row=i, start_column=2, end_row=i, end_column=8)
            c.alignment = WRAP
            if v:
                ws.row_dimensions[i].height = min(15 * (v.count("\n") + 1), 120)

    r = len(info) + 3
    ws.cell(row=r, column=1, value="Field statistics").font = SEC_FONT
    hdr = r + 1
    end = _table(ws, hdr, FIELD_COLS, res.fields)
    ws.freeze_panes = ws.cell(row=hdr + 1, column=2)
    if res.fields:
        ws.auto_filter.ref = f"A{hdr}:{get_column_letter(len(FIELD_COLS))}{end - 1}"
    _widths(ws, FIELD_COLS)

    r = end + 1
    ws.cell(row=r, column=1, value="Picklist / code-list usage").font = SEC_FONT
    if res.picklists:
        r = _table(ws, r + 1, PICK_COLS, res.picklists)
    else:
        ws.cell(row=r + 1, column=1, value="No picklist or code-list fields.")
        r += 2

    r += 1
    title = f"Last-modified distribution ({res.last_modified_field})" if res.last_modified_field \
        else "Last-modified distribution"
    ws.cell(row=r, column=1, value=title).font = SEC_FONT
    if res.last_modified:
        _table(ws, r + 1, LM_COLS, res.last_modified)
    else:
        ws.cell(row=r + 1, column=1, value="No last-modified field found or no parseable dates.")


SUMMARY_COLS = ["System", "Object", "Core", "Status", "Reason", "Rows in export", "Count-query result",
                "UI count", "Export vs count query", "Export vs UI", "Fields profiled", "Fields excluded",
                "Fields flagged", "Last modified (min)", "Last modified (max)", "Modified in last 12 months",
                "Export files"]


def write(path: Path, system: str, results: list[ObjectResult], run_info: list[tuple[str, str]]):
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws["A1"] = f"Data profile · {system}"
    ws["A1"].font = TITLE_FONT
    ws["A2"] = ("Yellow cells are for manual entry. Type the count shown in the system UI into "
                "'UI count'; the reconciliation columns update automatically.")
    hdr = 4
    used = set()
    tab_names = {}
    for res in results:
        if res.status == "Profiled":
            tab_names[res.object] = _sheet_name(res.object, used)

    rows = []
    for res in results:
        lm = [x for x in res.last_modified if x["Period"] != "(unparseable)"]
        rows.append({
            "System": res.system, "Object": res.object, "Core": "Yes" if res.core else "No",
            "Status": res.status, "Reason": res.reason,
            "Rows in export": res.profiled_rows, "Count-query result": res.source_count,
            "UI count": res.ui_count,
            "Fields profiled": len(res.fields) if res.status == "Profiled" else None,
            "Fields excluded": len([e for e in res.excluded if "not found" not in e.reason]) or None,
            "Fields flagged": sum(1 for f in res.fields if f.get("Flags")) if res.status == "Profiled" else None,
            "Last modified (min)": lm[0]["Period"] if lm else None,
            "Last modified (max)": lm[-1]["Period"] if lm else None,
            "Modified in last 12 months": res.recent_share,
            "Export files": "\n".join(res.files),
        })
    end = _table(ws, hdr, SUMMARY_COLS, rows)
    col = {c: get_column_letter(i + 1) for i, c in enumerate(SUMMARY_COLS)}
    for i, res in enumerate(results, start=hdr + 1):
        e, q, u = (f"{col['Rows in export']}{i}", f"{col['Count-query result']}{i}", f"{col['UI count']}{i}")
        for target, other in (("Export vs count query", q), ("Export vs UI", u)):
            st = f"{col['Status']}{i}"
            ws[f"{col[target]}{i}"] = (f'=IF({st}<>"Profiled","n/a",IF(OR({e}="",{other}=""),"Pending",'
                                       f'IF({e}={other},"Match","MISMATCH ("&TEXT({e}-{other},"+#,##0;-#,##0")&")")))')
        ws[u].fill = INPUT_FILL
        ws[f"{col['Status']}{i}"].fill = PatternFill("solid", fgColor=STATUS_FILL.get(res.status, "FFFFFF"))
        if res.object in tab_names:
            c = ws[f"{col['Object']}{i}"]
            c.hyperlink = f"#'{tab_names[res.object]}'!A1"
            c.font = Font(color="0563C1", underline="single")
    ws.freeze_panes = ws.cell(row=hdr + 1, column=3)
    if rows:
        ws.auto_filter.ref = f"A{hdr}:{get_column_letter(len(SUMMARY_COLS))}{end - 1}"
    _widths(ws, SUMMARY_COLS)
    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 26

    for res in results:
        if res.status == "Profiled":
            _object_tab(wb.create_sheet(tab_names[res.object]), res)

    ex = wb.create_sheet("Excluded fields")
    ex["A1"] = ("Fields excluded before extraction (names only; no values are read), and fields kept by "
                "allow_fields although a sensitive name pattern matched them")
    ex["A1"].font = SEC_FONT
    ex_cols = ["Object", "Field", "Status", "Reason"]
    ex_rows = [{"Object": r.object, "Field": e.name, "Status": "Excluded", "Reason": e.reason}
               for r in results for e in r.excluded]
    ex_rows += [{"Object": r.object, "Field": a.name, "Status": "Allowed (profiled)", "Reason": a.reason}
                for r in results for a in r.allowed]
    _table(ex, 3, ex_cols, ex_rows)
    _widths(ex, ex_cols)
    ex.column_dimensions["A"].width = 26

    ri = wb.create_sheet("Run info")
    for i, (k, v) in enumerate(run_info, start=1):
        ri.cell(row=i, column=1, value=k).font = LABEL_FONT
        ri.cell(row=i, column=2, value=v).alignment = WRAP
    ri.column_dimensions["A"].width = 34
    ri.column_dimensions["B"].width = 110

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        wb.save(path)
    except PermissionError as e:
        from .config import ConfigError
        raise ConfigError(f"Cannot write {path}: the file is open in Excel or the folder is read-only.") from e
