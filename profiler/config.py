"""Loads and validates the profiling config (YAML)."""
from __future__ import annotations

import os
from pathlib import Path

import yaml

DEFAULT_SETTINGS = {
    "top_n": 10,                 # top values per field
    "pattern_top_n": 10,         # top format patterns per field
    "max_pattern_length": 40,    # longer patterns are truncated
    "picklist_max_distinct": 50, # unknown-type fields at or below this are treated as code lists
    "last_modified_bucket": "month",  # month | year
    "keep_extracts": False,      # raw extracts are deleted after profiling unless True
    "chunk_size": 50000,
    # Encodings tried in order for CSV exports. Excel "CSV (Comma delimited)" on Windows saves cp1252.
    "csv_encodings": ["utf-8-sig", "cp1252"],
}

DEFAULT_SENSITIVE = {
    # Field names matching any of these (case-insensitive regex) are excluded everywhere.
    "exclude_name_patterns": [],
    # Salesforce FieldDefinition.SecurityClassification values to exclude.
    "exclude_security_classifications": [],
    # Value detectors: if a profiled field's values look like these, its values are masked
    # in the workbook and the field is flagged for review. Values are never printed.
    "value_detectors": ["ssn", "card_number"],
}


class ConfigError(Exception):
    pass


def load(path: str | Path) -> dict:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Config not found: {path}")
    with path.open(encoding="utf-8-sig") as fh:
        cfg = yaml.safe_load(fh) or {}

    cfg.setdefault("workspace", {})
    cfg["settings"] = {**DEFAULT_SETTINGS, **(cfg.get("settings") or {})}
    cfg["sensitive"] = {**DEFAULT_SENSITIVE, **(cfg.get("sensitive") or {})}
    cfg["_base_dir"] = str(path.resolve().parent.parent)  # repo folder (config/ lives inside it)
    systems = cfg.get("systems") or {}
    if not systems:
        raise ConfigError("Config has no systems.")
    for sname, sysc in systems.items():
        if "type" not in sysc:
            raise ConfigError(f"System '{sname}' has no type.")
        lang = sysc.get("query_language")
        if lang and lang.lower() not in ("soql", "suiteql", "sql"):
            raise ConfigError(f"System '{sname}': query_language must be soql, suiteql or sql.")
        objs = sysc.get("objects") or []
        if not objs:
            raise ConfigError(f"System '{sname}' has no objects.")
        seen = set()
        for o in objs:
            if "name" not in o:
                raise ConfigError(f"System '{sname}': an object has no name.")
            if o["name"] in seen:
                raise ConfigError(f"System '{sname}': object '{o['name']}' listed twice.")
            seen.add(o["name"])
    return cfg


def resolve_path(cfg: dict, p: str) -> Path:
    pp = Path(os.path.expandvars(p))
    return pp if pp.is_absolute() else Path(cfg["_base_dir"]) / pp


def env(name: str, required: bool = True) -> str | None:
    val = os.environ.get(name)
    if required and not val:
        raise ConfigError(f"Environment variable {name} is not set.")
    return val
