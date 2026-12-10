"""Reads earlier profiling runs back from their JSON files.

Lets a system be profiled a few tables at a time (export, profile, delete the
export to free space), then combined into one workbook at the end. The JSON
files hold statistics only, never the exported rows.
"""
from __future__ import annotations

import json
from dataclasses import fields as dc_fields
from pathlib import Path

from .model import AllowedField, ExcludedField, ObjectResult

_RESULT_FIELDS = {f.name for f in dc_fields(ObjectResult)}


def from_dict(d: dict) -> ObjectResult:
    d = {k: v for k, v in d.items() if k in _RESULT_FIELDS}
    d["excluded"] = [ExcludedField(**e) for e in d.get("excluded") or []]
    d["allowed"] = [AllowedField(**e) for e in d.get("allowed") or []]   # absent in older run files
    return ObjectResult(**d)


def run_files(out_dir: Path, system: str) -> list[Path]:
    """Per-run JSON files, oldest first (the timestamp in the name sorts chronologically)."""
    if not out_dir.exists():
        return []
    return sorted(p for p in out_dir.glob(f"{system}_data_profile_*.json") if "_combined_" not in p.name)


def latest(out_dir: Path, system: str) -> dict[str, ObjectResult]:
    """Latest result per object (case-insensitive name).

    A successful (Profiled) result wins over a later failure, so deleting an export
    after profiling it and accidentally re-running doesn't lose the good result.
    The later failure is kept as a warning on the object.
    """
    best: dict[str, ObjectResult] = {}
    later_fail: dict[str, ObjectResult] = {}
    for path in run_files(out_dir, system):
        try:
            items = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for d in items:
            r = from_dict(d)
            key = r.object.lower()
            cur = best.get(key)
            if r.status == "Profiled" or cur is None or cur.status != "Profiled":
                best[key] = r
                later_fail.pop(key, None)
            elif r.status == "Failed":
                later_fail[key] = r
    for key, f in later_fail.items():
        best[key].warnings.append(f"A later run ({f.started}) failed and was ignored: {f.reason}")
    return best
