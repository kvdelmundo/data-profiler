"""Guards that keep profiling inside the rules:

* runs only in the approved (US-hosted) workspace
* sensitive fields are removed from the field list *before* any query is built
* extracts are checked to contain only allow-listed columns
* profiled values that look like sensitive data are masked and flagged
"""
from __future__ import annotations

import os
import re
import socket

from .config import ConfigError
from .model import AllowedField, ExcludedField, FieldMeta


# ---------------------------------------------------------------- workspace guard
def check_workspace(cfg: dict) -> None:
    """Refuse to run unless the workspace markers in config are present.

    workspace:
      require_env: {PROFILING_REGION: US}      # every pair must match exactly
      allowed_hostnames: ['^us-.*\\.corp$']   # optional regexes; one must match
    """
    ws = cfg.get("workspace") or {}
    for key, expected in (ws.get("require_env") or {}).items():
        actual = os.environ.get(key)
        if actual != str(expected):
            raise ConfigError(
                f"Workspace check failed: {key}={actual!r}, expected {expected!r}. "
                "Profiling may only run in the US-hosted workspace."
            )
    patterns = ws.get("allowed_hostnames") or []
    if patterns:
        host = socket.getfqdn()
        if not any(re.search(p, host) for p in patterns):
            raise ConfigError(
                f"Workspace check failed: host {host!r} is not an allowed profiling host."
            )


# ---------------------------------------------------------------- field exclusion
def split_fields(fields: list[FieldMeta], obj_cfg: dict, cfg: dict
                 ) -> tuple[list[FieldMeta], list[ExcludedField], list[AllowedField], list[str]]:
    """Return (allowed, excluded, overridden, warnings). Excluded fields are never queried.

    `allow_fields` only overrides name-pattern matches: exclude_fields, security
    classifications, binary types and include_only still apply. Overridden fields
    are returned separately so they are reported but not counted as excluded.
    """
    sens = cfg["sensitive"]
    name_patterns = [re.compile(p, re.I) for p in
                     (sens.get("exclude_name_patterns") or []) + (obj_cfg.get("exclude_name_patterns") or [])]
    explicit = {f.lower() for f in (obj_cfg.get("exclude_fields") or [])}
    allow = {f.lower() for f in (obj_cfg.get("allow_fields") or [])}
    classes = {c.lower() for c in
               (sens.get("exclude_security_classifications") or [])
               + (obj_cfg.get("exclude_security_classifications") or [])}
    include_only = obj_cfg.get("include_only")
    include_only = {f.lower() for f in include_only} if include_only else None
    mask = {f.lower() for f in (obj_cfg.get("mask_values") or [])}

    allowed, excluded, overridden, warnings = [], [], [], []
    for f in fields:
        low = f.name.lower()
        matched = next((p for p in name_patterns if p.search(f.name)), None)
        if low in explicit:
            excluded.append(ExcludedField(f.name, "Listed in exclude_fields"))
            if low in allow:
                warnings.append(f"{f.name} is in both exclude_fields and allow_fields; it stays excluded.")
        elif matched and low not in allow:
            excluded.append(ExcludedField(f.name, "Matches a sensitive name pattern"))
        elif f.security_classification and f.security_classification.lower() in classes:
            excluded.append(ExcludedField(f.name, f"Security classification: {f.security_classification}"))
        elif f.type == "binary":
            excluded.append(ExcludedField(f.name, f"Binary column ({f.source_type}); not profiled"))
        elif include_only is not None and low not in include_only:
            excluded.append(ExcludedField(f.name, "Not in include_only list"))
        else:
            if matched:
                overridden.append(AllowedField(
                    f.name, f"Allowed by allow_fields (matched pattern: {matched.pattern})"))
            if low in mask:
                f.mask_values = True
            allowed.append(f)

    # Explicit exclusions that don't exist in the source are worth knowing about (typos).
    present = {f.name.lower() for f in fields}
    for name in explicit - present:
        excluded.append(ExcludedField(name, "Listed in exclude_fields but not found in source"))
    for name in sorted(allow - present):
        excluded.append(ExcludedField(name, "Listed in allow_fields but not found in source"))
    return allowed, excluded, overridden, warnings


def assert_columns(columns, allowed: list[FieldMeta], where: str) -> None:
    """Abort if an extract contains anything that is not allow-listed."""
    ok = {f.name.lower() for f in allowed}
    extra = [c for c in columns if str(c).lower() not in ok]
    if extra:
        raise ConfigError(
            f"{where}: extract contains columns that are not allow-listed: {extra}. "
            "Stopping so no excluded data is profiled."
        )


# ---------------------------------------------------------------- value detectors
_SSN = re.compile(r"^\d{3}-?\d{2}-?\d{4}$")
_DIGITS = re.compile(r"\D")


def _luhn(num: str) -> bool:
    total, alt = 0, False
    for ch in reversed(num):
        d = ord(ch) - 48
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def _is_card(v: str) -> bool:
    digits = _DIGITS.sub("", v)
    if not 13 <= len(digits) <= 19:
        return False
    if len(v) - len(digits) > 4:  # too much punctuation to be a card number
        return False
    return _luhn(digits)


DETECTORS = {
    "ssn": lambda v: bool(_SSN.match(v)),
    "card_number": _is_card,
}


def detect(values, names: list[str], sample: int = 5000, threshold: float = 0.2) -> list[str]:
    """Return detector names that match more than `threshold` of a sample of values."""
    vals = [str(v).strip() for v in values[:sample] if v is not None and str(v).strip()]
    if not vals:
        return []
    hits = []
    for n in names:
        fn = DETECTORS.get(n)
        if fn and sum(1 for v in vals if fn(v)) / len(vals) > threshold:
            hits.append(n)
    return hits
