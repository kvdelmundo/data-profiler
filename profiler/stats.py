"""Field-level and object-level statistics, computed from exported data.

All values arrive as strings (exports are read with dtype=str) so the original
formatting is kept for pattern profiling; numbers and dates are parsed here.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

import pandas as pd

from . import model as M
from .safety import detect

_NUM_RE = re.compile(r"^[+-]?(\d{1,3}(,\d{3})+|\d+)?(\.\d+)?([eE][+-]?\d+)?$")
_DATEISH_RE = re.compile(r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}")
_TIME_RE = re.compile(r"\d{1,2}:\d{2}")
_BOOL_SET = {"true", "false", "yes", "no", "y", "n", "t", "f"}

LONG_TEXT_LEN = 255
VALUE_DISPLAY_LEN = 60


# ---------------------------------------------------------------- helpers
def to_pattern(v: str, max_len: int) -> str:
    """'AB-1234 x' -> 'AA-9999 a'. Letters/digits are generalised, everything else is kept."""
    out = []
    for ch in v:
        if "A" <= ch <= "Z":
            out.append("A")
        elif "a" <= ch <= "z":
            out.append("a")
        elif "0" <= ch <= "9":
            out.append("9")
        elif ch.isalpha():
            out.append("A" if ch.isupper() else "a")
        else:
            out.append(ch)
    p = "".join(out)
    return p if len(p) <= max_len else p[:max_len] + f"…(len {len(v)})"


def _length_bucket(n: int) -> str:
    for lim in (50, 255, 1000, 4000, 32000):
        if n <= lim:
            return f"text ≤{lim} chars"
    return "text >32000 chars"


def _short(v) -> str:
    s = str(v)
    return s if len(s) <= VALUE_DISPLAY_LEN else s[:VALUE_DISPLAY_LEN] + "…"


def _fmt_counts(vc: pd.Series, total: int, n: int) -> str:
    parts = []
    for val, cnt in vc.head(n).items():
        pct = 100.0 * cnt / total if total else 0
        parts.append(f"{_short(val)}  ({cnt:,}; {pct:.1f}%)")
    return "\n".join(parts)


def parse_dates(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s, errors="coerce", utc=True, format="mixed")


def parse_numbers(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s.str.replace(",", "", regex=False).str.strip(), errors="coerce")


def infer_type(nonnull: pd.Series, vc: pd.Series, settings: dict) -> str:
    """Best-effort type for fields with no metadata."""
    if nonnull.empty:
        return M.STRING
    sample = vc.index.to_series().astype(str).str.strip().head(5000)
    if sample.str.lower().isin(_BOOL_SET).all():
        return M.BOOLEAN
    if sample.str.match(_NUM_RE).all() and sample.str.len().gt(0).all():
        return M.NUMBER
    if sample.str.match(_DATEISH_RE).mean() > 0.98 and parse_dates(sample).notna().mean() > 0.98:
        return M.DATETIME if sample.str.contains(_TIME_RE).any() else M.DATE
    if nonnull.str.len().max() > LONG_TEXT_LEN:
        return M.LONG_TEXT
    if len(vc) <= settings["picklist_max_distinct"] and len(nonnull) >= 4 * len(vc):
        return M.PICKLIST
    return M.STRING


# ---------------------------------------------------------------- field profile
def profile_field(raw: pd.Series, meta: M.FieldMeta, settings: dict, detectors: list[str],
                  now: datetime | None = None) -> tuple[dict, list[dict]]:
    """Return (field_stats_row, picklist_rows)."""
    now = now or datetime.now(timezone.utc)
    rows = len(raw)
    top_n = settings["top_n"]
    s = raw.astype("string")

    null_mask = s.isna()
    stripped = s.str.strip()
    blank_mask = ~null_mask & (stripped == "")
    nonnull = s[~null_mask & ~blank_mask]
    n_null, n_blank, n_pop = int(null_mask.sum()), int(blank_mask.sum()), len(nonnull)

    is_multi = "multi" in meta.source_type.lower()
    vc = nonnull.value_counts(dropna=True)  # distinct values with counts, descending
    ftype = meta.type
    inferred = False
    if ftype == M.UNKNOWN:
        ftype, inferred = infer_type(nonnull, vc, settings), True

    flags: list[str] = []
    stat = {
        "Field": meta.name,
        "Label": meta.label,
        "Type": ftype + (" (inferred)" if inferred else "") if not meta.source_type else meta.source_type,
        "Row count": rows,
        "Null count": n_null,
        "% Null": (n_null / rows) if rows else None,
        "Blank (whitespace) count": n_blank,
        "Populated count": n_pop,
        "% Populated": (n_pop / rows) if rows else None,
        "Distinct count": int(len(vc)),
        "% Distinct": (len(vc) / n_pop) if n_pop else None,
        "Min": None, "Max": None,
        "Min length": int(nonnull.str.len().min()) if n_pop else None,
        "Max length": int(nonnull.str.len().max()) if n_pop else None,
        "Pattern count": None,
        "Top patterns": "",
        "Top values": "",
        "Date min": None, "Date max": None,
        "Picklist values defined": None, "Picklist values used": None,
        "Defined but unused": "", "Used but not defined": "",
        "Flags": "",
    }

    # ---- masking decision: never show values for long text, masked fields, or detector hits
    hits = detect(list(vc.index[:5000]), detectors) if n_pop else []
    masked = meta.mask_values or ftype == M.LONG_TEXT or bool(hits)
    if hits:
        flags.append("Values look like " + "/".join(hits) + " — masked, review whether this field belongs in scope")
    elif meta.mask_values:
        flags.append("Values masked by config")

    # ---- patterns (computed on distinct values, weighted by count, so it is exact and fast)
    if n_pop:
        if ftype == M.LONG_TEXT:
            pats = vc.groupby(vc.index.to_series().str.len().map(_length_bucket).values).sum()
        else:
            keys = vc.index.to_series().map(lambda v: to_pattern(v, settings["max_pattern_length"]))
            pats = vc.groupby(keys.values).sum()
        pats = pats.sort_values(ascending=False)
        stat["Pattern count"] = int(len(pats))
        stat["Top patterns"] = _fmt_counts(pats, n_pop, settings["pattern_top_n"])
        if ftype in (M.STRING, M.ID) and len(pats) > 1 and pats.iloc[0] / n_pop < 0.8:
            flags.append(f"Mixed formats ({len(pats)} patterns)")

    # ---- min/max/date range by type
    if n_pop:
        if ftype == M.NUMBER:
            nums = parse_numbers(nonnull)
            bad = int(nums.isna().sum())
            if bad:
                flags.append(f"{bad:,} non-numeric values")
            if nums.notna().any():
                stat["Min"], stat["Max"] = float(nums.min()), float(nums.max())
        elif ftype in (M.DATE, M.DATETIME):
            d = parse_dates(nonnull)
            bad = int(d.isna().sum())
            if bad:
                flags.append(f"{bad:,} unparseable dates")
            if d.notna().any():
                dmin, dmax = d.min(), d.max()
                fmt = "%Y-%m-%d" if ftype == M.DATE else "%Y-%m-%d %H:%M:%S"
                stat["Date min"], stat["Date max"] = dmin.strftime(fmt), dmax.strftime(fmt)
                stat["Min"], stat["Max"] = stat["Date min"], stat["Date max"]
                fut = int((d > pd.Timestamp(now)).sum())
                old = int((d < pd.Timestamp("1900-01-01", tz="UTC")).sum())
                if fut:
                    flags.append(f"{fut:,} future dates")
                if old:
                    flags.append(f"{old:,} dates before 1900")
        elif not masked and ftype != M.BOOLEAN:
            stat["Min"], stat["Max"] = _short(vc.index.min()), _short(vc.index.max())

    # ---- top values
    if n_pop and not masked:
        if len(vc) == n_pop and n_pop > 1:
            stat["Top values"] = "(all values unique)"
        else:
            stat["Top values"] = _fmt_counts(vc, rows, top_n)
    elif masked and n_pop:
        stat["Top values"] = "(long text: values not shown)" if ftype == M.LONG_TEXT and not (hits or meta.mask_values) else "(masked)"
        stat["Min"] = stat["Max"] = None
        if hits or meta.mask_values:
            stat["Date min"] = stat["Date max"] = None

    # ---- picklist usage
    pick_rows: list[dict] = []
    if (meta.picklist or ftype == M.PICKLIST or is_multi) and n_pop and not masked:
        used = nonnull.str.split(";").explode().str.strip() if is_multi else nonnull
        uvc = used.value_counts()
        defined = {p.value: p for p in meta.picklist}
        if defined:
            for p in meta.picklist:
                c = int(uvc.get(p.value, 0))
                pick_rows.append({"Field": meta.name, "Value": _short(p.value),
                                  "Defined": "Yes", "Active": "Yes" if p.active else "No",
                                  "Count": c, "% of populated": c / n_pop})
            extra = [v for v in uvc.index if v not in defined]
            for v in extra:
                c = int(uvc[v])
                pick_rows.append({"Field": meta.name, "Value": _short(v), "Defined": "No",
                                  "Active": "", "Count": c, "% of populated": c / n_pop})
            used_defined = sum(1 for v in defined if uvc.get(v, 0) > 0)
            unused = [v for v in defined if uvc.get(v, 0) == 0]
            inactive_used = [p.value for p in meta.picklist if not p.active and uvc.get(p.value, 0) > 0]
            stat["Picklist values defined"] = len(defined)
            stat["Picklist values used"] = used_defined
            stat["Defined but unused"] = "\n".join(_short(v) for v in unused[:25]) + (
                f"\n…+{len(unused) - 25} more" if len(unused) > 25 else "")
            stat["Used but not defined"] = "\n".join(_short(v) for v in extra[:25]) + (
                f"\n…+{len(extra) - 25} more" if len(extra) > 25 else "")
            if extra:
                flags.append(f"{len(extra)} values not in picklist definition")
            if inactive_used:
                flags.append(f"{len(inactive_used)} inactive picklist values still in use")
        else:  # code list with no metadata: report observed values
            for v, c in uvc.head(settings["picklist_max_distinct"]).items():
                pick_rows.append({"Field": meta.name, "Value": _short(v), "Defined": "n/a (no metadata)",
                                  "Active": "", "Count": int(c), "% of populated": c / n_pop})
            stat["Picklist values used"] = int(len(uvc))

    # ---- general flags
    if rows and n_pop == 0:
        flags.append("Always empty")
    elif rows and n_null / rows > 0.95:
        flags.append(">95% null")
    if n_pop and len(vc) == 1 and n_pop > 1:
        flags.append("Constant value")
    if n_pop > 1 and len(vc) == n_pop and ftype in (M.STRING, M.ID):
        flags.append("Unique (candidate key)")
    if n_blank:
        flags.append(f"{n_blank:,} whitespace-only values")
    if n_pop and ftype not in (M.LONG_TEXT,) and (nonnull != nonnull.str.strip()).any():
        flags.append("Leading/trailing spaces")
    stat["Flags"] = "; ".join(flags)
    return stat, pick_rows


# ---------------------------------------------------------------- object-level
LAST_MOD_CANDIDATES = ["lastmodifieddate", "last_modified_date", "lastmodified", "last_modified",
                       "modified_date", "modifieddate", "updated_at", "date_last_modified", "systemmodstamp"]


def find_last_modified(columns, configured: str | None) -> str | None:
    if configured:
        for c in columns:
            if c.lower() == configured.lower():
                return c
        return None
    lower = {c.lower(): c for c in columns}
    for cand in LAST_MOD_CANDIDATES:
        if cand in lower:
            return lower[cand]
    return None


def last_modified_distribution(s: pd.Series, bucket: str) -> list[dict]:
    d = parse_dates(s.dropna().astype("string"))
    d = d.dropna()
    if d.empty:
        return []
    fmt = "%Y" if bucket == "year" else "%Y-%m"
    keys = d.dt.tz_convert(None).dt.strftime(fmt)
    vc = keys.value_counts().sort_index()
    total = int(vc.sum())
    out, cum = [], 0
    for k, c in vc.items():
        cum += int(c)
        out.append({"Period": k, "Records": int(c), "% of records": c / total, "Cumulative %": cum / total})
    unparsed = int(s.notna().sum()) - total
    if unparsed:
        out.append({"Period": "(unparseable)", "Records": unparsed, "% of records": None, "Cumulative %": None})
    return out
