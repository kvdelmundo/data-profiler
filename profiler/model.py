"""Shared data structures."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# Normalised field types used by the stats engine.
STRING = "string"
LONG_TEXT = "long_text"      # textarea / memo / clob: profiled by length, values never shown
NUMBER = "number"
DATE = "date"
DATETIME = "datetime"
BOOLEAN = "boolean"
ID = "id"                    # record ids and lookups / foreign keys
PICKLIST = "picklist"
UNKNOWN = "unknown"          # inferred from the data at profile time
BINARY = "binary"            # varbinary/image/rowversion etc.: excluded, not profileable


@dataclass
class PicklistValue:
    value: str
    active: bool = True


@dataclass
class FieldMeta:
    name: str
    type: str = UNKNOWN
    label: str = ""
    source_type: str = ""            # type as the source system reports it
    picklist: list[PicklistValue] = field(default_factory=list)
    security_classification: str = ""
    mask_values: bool = False         # never show min/max/top values for this field


@dataclass
class ExcludedField:
    name: str
    reason: str


@dataclass
class AllowedField:
    """A field kept by allow_fields although a sensitive name pattern matched it."""
    name: str
    reason: str


@dataclass
class ObjectResult:
    system: str
    object: str
    core: bool
    status: str                       # Profiled | Deferred | Failed
    reason: str = ""
    source_count: Optional[int] = None
    profiled_rows: Optional[int] = None
    ui_count: Optional[int] = None
    sampled: bool = False
    fields: list = field(default_factory=list)          # list[dict] field stats
    picklists: list = field(default_factory=list)       # list[dict]
    last_modified: list = field(default_factory=list)   # list[dict]
    last_modified_field: str = ""
    excluded: list[ExcludedField] = field(default_factory=list)
    allowed: list[AllowedField] = field(default_factory=list)   # allow_fields overrides of name patterns
    query_file: str = ""
    count_query: str = ""
    warnings: list[str] = field(default_factory=list)
    profile_mode: str = ""            # "in-memory" | "chunked" ("" in runs made before chunked mode)
    files: list[str] = field(default_factory=list)
    file_hashes: list[str] = field(default_factory=list)   # "name  sha256=..." per input file
    recent_share: Optional[float] = None
    started: str = ""
    seconds: float = 0.0
