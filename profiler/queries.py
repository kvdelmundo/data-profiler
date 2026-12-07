"""Builds the extraction and count queries from the allow-listed fields.

The queries are written to queries/<system>/ so they can be committed, reviewed,
and run by whoever has production access (Data Loader, Salesforce Inspector,
SuiteQL / SuiteAnalytics, a SQL client). Nothing here connects to a system.
Output is deterministic (no timestamps) so git diffs only show real changes.
"""
from __future__ import annotations

from pathlib import Path

from .model import FieldMeta

EXT = {"soql": "soql", "suiteql": "sql", "sql": "sql"}


def _quote(name: str, q: str) -> str:
    if not q:
        return name
    if q == "[]":
        return f"[{name}]"
    return f"{q}{name}{q}"


def build(lang: str, source_name: str, fields: list[FieldMeta], where: str | None,
          quote: str = "") -> tuple[str, str]:
    """Return (extract_query, count_query)."""
    lang = lang.lower()
    w = f"\nWHERE {where}" if where else ""
    if lang == "soql":
        cols = ",\n  ".join(f.name for f in fields)
        return (f"SELECT\n  {cols}\nFROM {source_name}{w}\n",
                f"SELECT COUNT() FROM {source_name}{w.replace(chr(10), ' ')}\n")
    if lang in ("suiteql", "sql"):
        q = quote if lang == "sql" else ""
        cols = ",\n  ".join(_quote(f.name, q) for f in fields)
        src = source_name if lang == "suiteql" else ".".join(_quote(p, q) for p in source_name.split("."))
        return (f"SELECT\n  {cols}\nFROM {src}{w}\n",
                f"SELECT COUNT(*) AS row_count FROM {src}{w.replace(chr(10), ' ')}\n")
    raise ValueError(f"Unknown query_language '{lang}' (use soql, suiteql or sql)")


def write(base: Path, system: str, obj: str, lang: str, extract: str, count: str) -> Path:
    d = base / system
    d.mkdir(parents=True, exist_ok=True)
    ext = EXT[lang.lower()]
    p = d / f"{obj}.{ext}"
    write_text(p, extract)
    write_text(d / f"{obj}.count.{ext}", count)
    return p


def write_text(path: Path, text: str) -> None:
    """UTF-8 with LF line endings on every OS, so generated files never show CRLF-only git diffs."""
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def metadata_queries(lang: str, source_name: str) -> dict[str, str]:
    """Queries that export field metadata (names, types, picklist values only — never data)."""
    lang = lang.lower()
    if lang == "soql":
        return {
            "fields.soql": ("SELECT QualifiedApiName, Label, DataType, SecurityClassification\n"
                            "FROM FieldDefinition\n"
                            f"WHERE EntityDefinition.QualifiedApiName = '{source_name}'\n"),
            "picklists.soql": ("SELECT EntityParticle.QualifiedApiName, Value, IsActive\n"
                               "FROM PicklistValueInfo\n"
                               f"WHERE EntityParticle.EntityDefinition.QualifiedApiName = '{source_name}'\n"),
        }
    if lang == "sql":
        schema, _, table = source_name.rpartition(".")
        w = f"TABLE_NAME = '{table}'" + (f" AND TABLE_SCHEMA = '{schema}'" if schema else "")
        return {"columns.sql": ("SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE\n"
                                "FROM INFORMATION_SCHEMA.COLUMNS\n"
                                f"WHERE {w}\nORDER BY ORDINAL_POSITION\n")}
    return {}  # SuiteQL: list fields in config (see README)
