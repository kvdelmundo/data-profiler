"""Field-level and object-level statistics, computed from exported data.

All values arrive as strings (exports are read with dtype=str) so the original
formatting is kept for pattern profiling; numbers and dates are parsed here.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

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
    d = pd.to_datetime(s, errors="coerce", utc=True, format="mixed")
    # Years outside 1-9999 (e.g. "-2" read as year -2) can't be formatted: count them as unparseable.
    return d.where((d.dt.year >= 1) & (d.dt.year <= 9999))


def parse_numbers(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s.str.replace(",", "", regex=False).str.strip(), errors="coerce")


def infer_type(nonnull: pd.Series, vc: pd.Series, settings: dict) -> str:
    """Best-effort type for fields with no metadata."""
    return _infer_type(vc, len(nonnull), int(nonnull.str.len().max()) if len(nonnull) else 0, settings)


def _infer_type(vc: pd.Series, n_pop: int, max_len: int, settings: dict) -> str:
    """infer_type on the full value->count map (vc sorted by count, descending)."""
    if not n_pop:
        return M.STRING
    sample = vc.index.to_series().astype(str).str.strip().head(5000)
    if sample.str.lower().isin(_BOOL_SET).all():
        return M.BOOLEAN
    if sample.str.match(_NUM_RE).all() and sample.str.len().gt(0).all():
        return M.NUMBER
    if sample.str.match(_DATEISH_RE).mean() > 0.98 and parse_dates(sample).notna().mean() > 0.98:
        return M.DATETIME if sample.str.contains(_TIME_RE).any() else M.DATE
    if max_len > LONG_TEXT_LEN:
        return M.LONG_TEXT
    if len(vc) <= settings["picklist_max_distinct"] and n_pop >= 4 * len(vc):
        return M.PICKLIST
    return M.STRING


# ---------------------------------------------------------------- field profile
def _merge_counts(target: dict, vc: pd.Series) -> None:
    """Add a chunk's value counts to a running map. Dict order stays first-appearance order."""
    pairs = zip(vc.index.tolist(), vc.to_numpy().tolist())
    if not target:
        target.update(pairs)
        return
    get = target.get
    for k, c in pairs:
        target[k] = get(k, 0) + c


def _sorted_counts(counts: dict) -> pd.Series:
    """Same order as Series.value_counts(): by count descending, ties in first-appearance order."""
    s = pd.Series(list(counts.values()), index=pd.Index(list(counts.keys()), dtype="string"), dtype="int64")
    return s.sort_values(ascending=False, kind="stable")


class FieldAccumulator:
    """Running state for one field, updated chunk by chunk, then finalized into the stats row.

    The state is exact (row/null counts plus a value->count map in first-appearance order),
    so the result does not depend on how the rows were split into chunks. Profiling a whole
    column in memory is the same thing with a single chunk.
    """

    def __init__(self, meta: M.FieldMeta):
        self.meta = meta
        self.rows = 0
        self.n_null = 0
        self.counts: dict[str, int] = {}   # populated (non-blank) values, unstripped
        self.blanks: dict[str, int] = {}   # whitespace-only values

    def update(self, raw: pd.Series) -> None:
        s = raw.astype("string")
        null_mask = s.isna()
        stripped = s.str.strip()
        blank_mask = ~null_mask & (stripped == "")
        self.rows += len(s)
        self.n_null += int(null_mask.sum())
        blanks = s[blank_mask]
        if len(blanks):
            _merge_counts(self.blanks, blanks.value_counts(sort=False))
        nonnull = s[~null_mask & ~blank_mask]
        if len(nonnull):
            _merge_counts(self.counts, nonnull.value_counts(sort=False))

    def distinct_entries(self) -> int:
        return len(self.counts) + len(self.blanks)

    def raw_value_counts(self) -> dict[str, int]:
        """Every non-null value (blanks included), as the last-modified distribution needs."""
        return {**self.counts, **self.blanks}

    def finalize(self, settings: dict, detectors: list[str],
                 now: datetime | None = None) -> tuple[dict, list[dict]]:
        return _finalize(self, settings, detectors, now)


def profile_field(raw: pd.Series, meta: M.FieldMeta, settings: dict, detectors: list[str],
                  now: datetime | None = None) -> tuple[dict, list[dict]]:
    """Return (field_stats_row, picklist_rows) for a whole column (a single chunk)."""
    acc = FieldAccumulator(meta)
    acc.update(raw)
    return acc.finalize(settings, detectors, now)


def _finalize(acc: FieldAccumulator, settings: dict, detectors: list[str],
              now: datetime | None = None) -> tuple[dict, list[dict]]:
    """Return (field_stats_row, picklist_rows)."""
    meta = acc.meta
    now = now or datetime.now(timezone.utc)
    rows = acc.rows
    top_n = settings["top_n"]
    n_null, n_blank, n_pop = acc.n_null, sum(acc.blanks.values()), sum(acc.counts.values())

    is_multi = "multi" in meta.source_type.lower()
    vc = _sorted_counts(acc.counts)          # distinct values with counts, descending
    distinct = vc.index.to_series().reset_index(drop=True)   # distinct values (string dtype)
    weights = vc.to_numpy()
    lens = distinct.str.len()
    ftype = meta.type
    inferred = False
    if ftype == M.UNKNOWN:
        ftype, inferred = _infer_type(vc, n_pop, int(lens.max()) if n_pop else 0, settings), True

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
        "Min length": int(lens.min()) if n_pop else None,
        "Max length": int(lens.max()) if n_pop else None,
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
            nums = parse_numbers(distinct)
            bad = int(weights[nums.isna().to_numpy()].sum())
            if bad:
                flags.append(f"{bad:,} non-numeric values")
            if nums.notna().any():
                stat["Min"], stat["Max"] = float(nums.min()), float(nums.max())
        elif ftype in (M.DATE, M.DATETIME):
            d = parse_dates(distinct)
            bad = int(weights[d.isna().to_numpy()].sum())
            if bad:
                flags.append(f"{bad:,} unparseable dates")
            if d.notna().any():
                dmin, dmax = d.min(), d.max()
                fmt = "%Y-%m-%d" if ftype == M.DATE else "%Y-%m-%d %H:%M:%S"
                stat["Date min"], stat["Date max"] = dmin.strftime(fmt), dmax.strftime(fmt)
                stat["Min"], stat["Max"] = stat["Date min"], stat["Date max"]
                fut = int(weights[(d > pd.Timestamp(now)).to_numpy()].sum())
                old = int(weights[(d < pd.Timestamp("1900-01-01", tz="UTC")).to_numpy()].sum())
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
        if is_multi:   # split "a;b" into its values, in first-appearance order
            parts: dict[str, int] = {}
            for v, c in acc.counts.items():
                for part in v.split(";"):
                    part = part.strip()
                    parts[part] = parts.get(part, 0) + c
            uvc = _sorted_counts(parts)
        else:
            uvc = vc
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
    if n_pop and ftype not in (M.LONG_TEXT,) and (distinct != distinct.str.strip()).any():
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
    """Distribution for a whole column (a single chunk)."""
    counts: dict[str, int] = {}
    _merge_counts(counts, s.dropna().astype("string").value_counts(sort=False))
    return last_modified_from_counts(counts, bucket)[0]


def last_modified_from_counts(counts: dict[str, int], bucket: str, now: datetime | None = None
                              ) -> tuple[list[dict], float | None]:
    """(distribution, share modified in the 12 months before `now`) from a value->count map
    of every non-null value of the last-modified field."""
    if not counts:
        return [], None
    keys = pd.Series(list(counts.keys()), dtype="string")
    weights = pd.Series(list(counts.values()), dtype="int64")
    d = parse_dates(keys)
    ok = d.notna().to_numpy()
    if not ok.any():
        return [], None
    d, w = d[ok], weights[ok]
    fmt = "%Y" if bucket == "year" else "%Y-%m"
    periods = d.dt.tz_convert(None).dt.strftime(fmt)
    vc = w.groupby(periods.to_numpy()).sum().sort_index()
    total = int(vc.sum())
    out, cum = [], 0
    for k, c in vc.items():
        cum += int(c)
        out.append({"Period": k, "Records": int(c), "% of records": c / total, "Cumulative %": cum / total})
    unparsed = int(weights.sum()) - total
    if unparsed:
        out.append({"Period": "(unparseable)", "Records": unparsed, "% of records": None, "Cumulative %": None})
    recent = None
    if now is not None:
        recent = float(int(w[(d >= pd.Timestamp(now - timedelta(days=365))).to_numpy()].sum()) / total)
    return out, recent
