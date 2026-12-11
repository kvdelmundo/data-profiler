"""Reads exported data files and optional field-metadata files.

Nothing here connects to a source system: every input is a file someone has
already exported (Data Loader, Salesforce Inspector, SuiteQL / saved search,
SQL client, CSV or Excel).
"""
from __future__ import annotations

import glob
import hashlib
from pathlib import Path

import pandas as pd

from . import model as M
from .config import ConfigError, resolve_path

# ---------------------------------------------------------------- type mapping
_TYPE_MAP = {
    # Salesforce
    "id": M.ID, "reference": M.ID, "string": M.STRING, "email": M.STRING, "phone": M.STRING,
    "url": M.STRING, "combobox": M.STRING, "encryptedstring": M.STRING, "textarea": M.LONG_TEXT,
    "picklist": M.PICKLIST, "multipicklist": M.PICKLIST, "boolean": M.BOOLEAN, "date": M.DATE,
    "datetime": M.DATETIME, "double": M.NUMBER, "currency": M.NUMBER, "percent": M.NUMBER,
    "int": M.NUMBER, "long": M.NUMBER, "time": M.STRING,
    # NetSuite / SQL
    "varchar": M.STRING, "varchar2": M.STRING, "nvarchar": M.STRING, "char": M.STRING,
    "nchar": M.STRING, "text": M.LONG_TEXT, "ntext": M.LONG_TEXT, "clob": M.LONG_TEXT,
    "nclob": M.LONG_TEXT, "memo": M.LONG_TEXT, "longtext": M.LONG_TEXT,
    "integer": M.NUMBER, "bigint": M.NUMBER, "smallint": M.NUMBER, "tinyint": M.NUMBER,
    "decimal": M.NUMBER, "numeric": M.NUMBER, "number": M.NUMBER, "float": M.NUMBER,
    "real": M.NUMBER, "money": M.NUMBER, "timestamp": M.DATETIME, "datetime2": M.DATETIME,
    "smalldatetime": M.DATETIME, "datetimeoffset": M.DATETIME, "bit": M.BOOLEAN, "bool": M.BOOLEAN,
    "uniqueidentifier": M.ID, "uuid": M.ID, "select": M.PICKLIST, "list": M.PICKLIST,
    # long text names used by Inspector / describe exports
    "long text area": M.LONG_TEXT, "rich text area": M.LONG_TEXT, "text area": M.STRING,
    "lookup": M.ID, "master-detail": M.ID, "checkbox": M.BOOLEAN, "date/time": M.DATETIME,
    "auto number": M.STRING, "encrypted text": M.STRING, "external lookup": M.ID,
    "hierarchy": M.ID, "picklist (multi-select)": M.PICKLIST,
    # SQL Server specifics
    "varbinary": M.BINARY, "binary": M.BINARY, "image": M.BINARY, "rowversion": M.BINARY,
    "geography": M.BINARY, "geometry": M.BINARY, "hierarchyid": M.BINARY, "sql_variant": M.STRING,
    "xml": M.LONG_TEXT, "smallmoney": M.NUMBER, "datetime": M.DATETIME,
}

_META_COLS = {
    "name": ["field", "field name", "api name", "apiname", "qualifiedapiname", "name", "column", "column_name", "fieldname"],
    "label": ["label", "field label", "display name"],
    "type": ["type", "data type", "datatype", "data_type", "field type"],
    "picklist": ["picklist values", "picklist", "values", "allowed values", "picklistvalues"],
    "inactive": ["inactive values", "inactive picklist values"],
    "security": ["security classification", "securityclassification", "data classification"],
    "maxlen": ["character_maximum_length", "max length", "length"],
}
_PICK_COLS = {
    "field": ["field", "field name", "api name", "entityparticle.qualifiedapiname", "qualifiedapiname"],
    "value": ["value", "picklist value", "api value"],
    "active": ["isactive", "active", "is active"],
}


def map_type(t: str, overrides: dict | None = None) -> str:
    t = (t or "").strip().lower()
    if overrides:
        ov = {k.lower(): v for k, v in overrides.items()}
        base0 = t.split("(")[0].strip()
        if t in ov or base0 in ov:
            return ov.get(t, ov.get(base0))
    if not t:
        return M.UNKNOWN
    base = t.split("(")[0].strip()
    if t.startswith("text("):            # Salesforce Text(255) is a short string, unlike SQL TEXT
        return M.STRING
    return _TYPE_MAP.get(t, _TYPE_MAP.get(base, M.UNKNOWN))


def _split_values(cell) -> list[str]:
    if cell is None or (isinstance(cell, float) and pd.isna(cell)):
        return []
    text = str(cell).replace("\r", "\n")
    for sep in ("\n", ";", "|"):
        if sep in text:
            return [v.strip() for v in text.split(sep) if v.strip()]
    return [text.strip()] if text.strip() else []


ENCODINGS: list[str] = ["utf-8-sig", "cp1252"]   # overridden from settings.csv_encodings
_ENC_CACHE: dict[Path, str] = {}


def detect_encoding(path: Path) -> str:
    """First encoding in ENCODINGS that decodes the whole file (checked once per file, streamed)."""
    path = Path(path)
    if path in _ENC_CACHE:
        return _ENC_CACHE[path]
    import codecs
    with path.open("rb") as fh:
        head = fh.read(4)
    if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        _ENC_CACHE[path] = "utf-16"
        return "utf-16"
    for enc in ENCODINGS:
        dec = codecs.getincrementaldecoder(enc)()
        try:
            with path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    dec.decode(chunk)
                dec.decode(b"", final=True)
        except (UnicodeDecodeError, LookupError):
            continue
        _ENC_CACHE[path] = enc
        return enc
    raise ConfigError(f"{path.name}: could not decode with any of {ENCODINGS}. "
                      "Re-save it as 'CSV UTF-8' or add its encoding to settings.csv_encodings.")


def _read_table(path: Path, sheet=None, usecols=None, nrows=None) -> pd.DataFrame:
    suf = path.suffix.lower()
    if suf in (".xlsx", ".xlsm", ".xls"):
        return pd.read_excel(path, sheet_name=sheet or 0, dtype=str, usecols=usecols,
                             nrows=nrows, keep_default_na=False)
    return pd.read_csv(path, dtype=str, usecols=usecols, nrows=nrows, keep_default_na=False,
                       encoding=detect_encoding(path), low_memory=False)


# ---------------------------------------------------------------- metadata
def load_metadata(cfg: dict, obj_cfg: dict, type_map: dict | None = None) -> list[M.FieldMeta] | None:
    """Field list from a metadata file, the config `fields:` block, or None (infer from data)."""
    fields: list[M.FieldMeta] = []
    if obj_cfg.get("metadata"):
        path = resolve_path(cfg, obj_cfg["metadata"])
        if not path.exists():
            raise ConfigError(f"Metadata file not found: {path}")
        df = _read_table(path, sheet=obj_cfg.get("metadata_sheet"))
        cols = {c.strip().lower(): c for c in df.columns}
        pick = {k: next((cols[a] for a in aliases if a in cols), None) for k, aliases in _META_COLS.items()}
        if not pick["name"]:
            raise ConfigError(f"{path}: no field-name column (expected one of {_META_COLS['name']}).")
        for _, r in df.iterrows():
            name = str(r[pick["name"]]).strip()
            if not name:
                continue
            src_t = str(r[pick["type"]]).strip() if pick["type"] else ""
            inactive = set(_split_values(r[pick["inactive"]])) if pick["inactive"] else set()
            vals = []
            for v in _split_values(r[pick["picklist"]]) if pick["picklist"] else []:
                active = True
                if v.lower().endswith("(inactive)"):
                    v, active = v[: -len("(inactive)")].strip(), False
                vals.append(M.PicklistValue(v, active and v not in inactive))
            ftype = map_type(src_t, type_map)
            if pick["maxlen"] and ftype == M.STRING:     # varchar(max) reports -1; very wide = free text
                try:
                    ml = int(float(str(r[pick["maxlen"]]).strip()))
                    if ml == -1 or ml > 4000:
                        ftype = M.LONG_TEXT
                        src_t = f"{src_t}({'max' if ml == -1 else ml})"
                except ValueError:
                    pass
            fields.append(M.FieldMeta(
                name=name, type=ftype, source_type=src_t,
                label=str(r[pick["label"]]).strip() if pick["label"] else "",
                picklist=vals,
                security_classification=str(r[pick["security"]]).strip() if pick["security"] else "",
            ))
    if obj_cfg.get("picklist_file"):     # e.g. a PicklistValueInfo export from Salesforce Inspector
        path = resolve_path(cfg, obj_cfg["picklist_file"])
        if not path.exists():
            raise ConfigError(f"Picklist file not found: {path}")
        df = _read_table(path)
        cols = {c.strip().lower(): c for c in df.columns}
        pick = {k: next((cols[a] for a in aliases if a in cols), None) for k, aliases in _PICK_COLS.items()}
        if not pick["field"] or not pick["value"]:
            raise ConfigError(f"{path}: needs field and value columns (got {list(df.columns)}).")
        by_name = {f.name.lower(): f for f in fields}
        seen: set[str] = set()
        for _, r in df.iterrows():
            fname = str(r[pick["field"]]).strip()
            meta = by_name.get(fname.lower())
            if meta is None:
                meta = M.FieldMeta(name=fname, type=M.PICKLIST, source_type="picklist")
                fields.append(meta)
                by_name[fname.lower()] = meta
            if fname.lower() not in seen:   # the picklist file replaces values from the metadata file
                meta.picklist, _ = [], seen.add(fname.lower())
            active = str(r[pick["active"]]).strip().lower() not in ("false", "0", "no", "n") \
                if pick["active"] else True
            meta.picklist.append(M.PicklistValue(str(r[pick["value"]]).strip(), active))
    for f in obj_cfg.get("fields") or []:  # config entries add to / override the metadata file
        if isinstance(f, str):
            f = {"name": f}
        existing = next((x for x in fields if x.name.lower() == f["name"].lower()), None)
        meta = existing or M.FieldMeta(name=f["name"])
        if "type" in f:
            meta.type, meta.source_type = map_type(f["type"], type_map), f["type"]
        if "label" in f:
            meta.label = f["label"]
        if "picklist" in f:
            meta.picklist = [M.PicklistValue(str(v)) for v in f["picklist"]]
        if not existing:
            fields.append(meta)
    return fields or None


# ---------------------------------------------------------------- data files
def data_files(cfg: dict, obj_cfg: dict) -> list[Path]:
    spec = obj_cfg.get("file")
    if not spec:
        raise ConfigError(f"Object '{obj_cfg['name']}' has no 'file' and is not deferred.")
    specs = spec if isinstance(spec, list) else [spec]
    out: list[Path] = []
    for sp in specs:
        pattern = str(resolve_path(cfg, sp))
        matches = sorted(glob.glob(pattern))
        if not matches:
            raise ConfigError(f"No export file matches {pattern}")
        out += [Path(m) for m in matches]
    return out


def header(path: Path, sheet=None) -> list[str]:
    """Column names only. No data rows are read."""
    return [str(c).strip() for c in _read_table(path, sheet=sheet, nrows=0).columns]


def read_columns(files: list[Path], columns: list[str], sheet=None, null_values=("",)) -> pd.DataFrame:
    """Read only the allow-listed columns. Excluded columns are never loaded into memory."""
    frames = []
    for f in files:
        hdr = header(f, sheet)
        lookup = {h.lower(): h for h in hdr}
        use = [lookup[c.lower()] for c in columns if c.lower() in lookup]
        df = _read_table(f, sheet=sheet, usecols=use)
        df.columns = [c.strip() for c in df.columns]
        frames.append(df)
    df = pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]
    nulls = set(null_values)
    return df.apply(lambda col: col.where(~col.isin(nulls), None))


EXCEL_SUFFIXES = (".xlsx", ".xlsm", ".xls")


def is_excel(path: Path) -> bool:
    return path.suffix.lower() in EXCEL_SUFFIXES


def iter_chunks(files: list[Path], columns: list[str], null_values=("",), chunk_rows: int = 200_000):
    """Yield the allow-listed columns of CSV exports in row chunks, files in order.

    Same parsing as read_columns (dtype=str, no NA guessing, detected encoding, null tokens),
    so every value is identical to the in-memory read. Columns are named as in `columns`.
    Excluded columns are never loaded: usecols holds only the requested columns.
    """
    nulls = set(null_values)
    for f in files:
        lookup = {h.lower(): h for h in header(f)}
        use = [lookup[c.lower()] for c in columns if c.lower() in lookup]
        canon = {c.lower(): c for c in columns}
        with pd.read_csv(f, dtype=str, usecols=use, keep_default_na=False, encoding=detect_encoding(f),
                         low_memory=False, chunksize=chunk_rows) as reader:
            for df in reader:
                df.columns = [canon.get(c.strip().lower(), c.strip()) for c in df.columns]
                yield df.apply(lambda col: col.where(~col.isin(nulls), None))


def read_sample(path: Path, columns: list[str], nrows: int) -> pd.DataFrame:
    """First rows of the allow-listed columns only (used to size column groups)."""
    lookup = {h.lower(): h for h in header(path)}
    use = [lookup[c.lower()] for c in columns if c.lower() in lookup]
    df = _read_table(path, usecols=use, nrows=nrows)
    df.columns = [c.strip() for c in df.columns]
    return df


def count_lines(path: Path) -> int:
    """Newlines in the file (an upper bound on rows; quoted multi-line values count extra)."""
    n = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            n += chunk.count(b"\n")
    return n


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
