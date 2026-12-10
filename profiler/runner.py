"""Profiles each configured object from its export file(s)."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pandas as pd

from . import inputs, model as M, queries, safety, stats
from .config import ConfigError, resolve_path


def resolve_fields(cfg: dict, obj_cfg: dict, header: list[str] | None, type_map: dict | None = None
                   ) -> tuple[list[M.FieldMeta], list[M.ExcludedField], list[M.AllowedField], list[str]]:
    """Combine metadata + export header, then remove sensitive fields."""
    warnings: list[str] = []
    metas = inputs.load_metadata(cfg, obj_cfg, type_map)
    if metas is None and header is None:
        raise ConfigError("No metadata file, no 'fields' list and no export to read field names from.")
    if metas is None:
        metas = [M.FieldMeta(name=h) for h in header]
    elif header is not None:
        known = {m.name.lower() for m in metas}
        extra = [h for h in header if h.lower() not in known]
        if extra:
            warnings.append(f"{len(extra)} export column(s) not in metadata; types inferred: "
                            + ", ".join(extra[:15]) + (" …" if len(extra) > 15 else ""))
            metas += [M.FieldMeta(name=h) for h in extra]
    allowed, excluded, overridden, split_warns = safety.split_fields(metas, obj_cfg, cfg)
    return allowed, excluded, overridden, warnings + split_warns


def _deferred(system: str, obj_cfg: dict) -> M.ObjectResult:
    return M.ObjectResult(system=system, object=obj_cfg["name"], core=bool(obj_cfg.get("core")),
                          status="Deferred", reason=str(obj_cfg["deferred"]),
                          ui_count=obj_cfg.get("ui_count"),
                          source_count=obj_cfg.get("count_query_result"))


def profile_object(cfg: dict, system: str, sys_cfg: dict, obj_cfg: dict,
                   now: datetime | None = None) -> M.ObjectResult:
    if obj_cfg.get("deferred"):
        return _deferred(system, obj_cfg)
    now = now or datetime.now(timezone.utc)
    st = cfg["settings"]
    res = M.ObjectResult(system=system, object=obj_cfg["name"], core=bool(obj_cfg.get("core")),
                         status="Profiled", ui_count=obj_cfg.get("ui_count"),
                         source_count=obj_cfg.get("count_query_result"),
                         started=now.isoformat(timespec="seconds"))
    t0 = time.time()
    lang = sys_cfg.get("query_language")
    if lang:
        res.query_file = f"queries/{system}/{obj_cfg['name']}.{queries.EXT[lang.lower()]}"
    try:
        files = inputs.data_files(cfg, obj_cfg)
        sheet = obj_cfg.get("sheet")
        header = inputs.header(files[0], sheet)
        for f in files[1:]:
            if {h.lower() for h in inputs.header(f, sheet)} != {h.lower() for h in header}:
                raise ConfigError(f"Export files have different columns: {files[0].name} vs {f.name}")
        res.files = [f.name for f in files]
        res.file_hashes = [f"{f.name}  sha256={inputs.sha256(f)[:16]}" for f in files]
        for f in files:
            if f.suffix.lower() == ".csv" and inputs.detect_encoding(f) not in ("utf-8-sig", "utf-8", "utf-16"):
                res.warnings.append(f"{f.name} read as {inputs.detect_encoding(f)} (not UTF-8).")
        lower = {h.lower(): h for h in header}

        allowed, excluded, overridden, warns = resolve_fields(cfg, obj_cfg, header, sys_cfg.get("type_map"))
        res.excluded = excluded
        res.allowed = overridden
        res.warnings += warns

        present_excluded = [e.name for e in excluded if e.name.lower() in lower]
        if present_excluded:
            policy = obj_cfg.get("on_excluded_columns") or sys_cfg.get("on_excluded_columns") or "error"
            msg = (f"Export contains {len(present_excluded)} excluded column(s): {', '.join(present_excluded)}. ")
            if policy == "error":
                raise ConfigError(msg + "Re-export using the generated query, or set "
                                  "on_excluded_columns: skip to profile without reading them.")
            res.warnings.append(msg + "They were not read, but the export file should be "
                                "replaced with one made from the generated query.")

        present = [f for f in allowed if f.name.lower() in lower]
        missing = [f.name for f in allowed if f.name.lower() not in lower]
        if missing:
            res.warnings.append(f"{len(missing)} allowed field(s) not in export: "
                                + ", ".join(missing[:20]) + (" …" if len(missing) > 20 else ""))
        if not present:
            raise ConfigError("None of the allowed fields are in the export.")

        null_values = sys_cfg.get("null_values") or st.get("null_values") or [""]
        df = inputs.read_columns(files, [lower[f.name.lower()] for f in present], sheet, null_values)
        safety.assert_columns(df.columns, allowed, f"{system}.{res.object}")
        res.profiled_rows = len(df)

        detectors = cfg["sensitive"].get("value_detectors") or []
        for meta in present:
            col = lower[meta.name.lower()]
            row, picks = stats.profile_field(df[col], meta, st, detectors, now)
            row["Field"] = meta.name
            res.fields.append(row)
            res.picklists += picks

        lm = stats.find_last_modified(df.columns, obj_cfg.get("last_modified_field"))
        if lm:
            res.last_modified_field = lm
            res.last_modified = stats.last_modified_distribution(df[lm], st["last_modified_bucket"])
            d = stats.parse_dates(df[lm].dropna().astype("string")).dropna()
            if len(d):
                res.recent_share = float((d >= pd.Timestamp(now - timedelta(days=365))).mean())
        elif obj_cfg.get("last_modified_field"):
            res.warnings.append(f"last_modified_field '{obj_cfg['last_modified_field']}' not in export")

        if res.source_count is not None and res.source_count != res.profiled_rows:
            res.warnings.append(f"Export has {res.profiled_rows:,} rows but the count query returned "
                                f"{res.source_count:,}.")
    except Exception as e:  # noqa: BLE001 — one bad object must not stop the run
        res.status, res.reason = "Failed", str(e)[:500]
        res.fields, res.picklists, res.last_modified = [], [], []
    res.seconds = round(time.time() - t0, 2)
    return res


def generate_queries(cfg: dict, system: str, sys_cfg: dict) -> list[tuple[str, str]]:
    """Write queries for every object that has metadata. Returns (object, message) pairs."""
    lang = sys_cfg.get("query_language")
    if not lang:
        return [("*", "skipped: system has no query_language")]
    out_dir = resolve_path(cfg, cfg.get("workspace", {}).get("queries_dir", "queries"))
    msgs = []
    for o in sys_cfg["objects"]:
        if o.get("deferred"):
            msgs.append((o["name"], f"deferred: {o['deferred']}"))
            continue
        src = o.get("source_name", o["name"])
        md = queries.metadata_queries(lang, src)
        for suffix, text in md.items():
            d = out_dir / system
            d.mkdir(parents=True, exist_ok=True)
            queries.write_text(d / f"{o['name']}.{suffix}", text)
        try:
            allowed, excluded, _, _ = resolve_fields(cfg, o, None, sys_cfg.get("type_map"))
        except ConfigError:
            msgs.append((o["name"], "metadata queries written; add the metadata export to config, "
                                    "then re-run to get the extraction query" if md else
                         "skipped: list the fields in config to get the extraction query"))
            continue
        ext, cnt = queries.build(lang, src, allowed, o.get("where"),
                                 sys_cfg.get("quote_identifiers", ""))
        p = queries.write(out_dir, system, o["name"], lang, ext, cnt)
        msgs.append((o["name"], f"{len(allowed)} fields, {len(excluded)} excluded -> {p.relative_to(out_dir.parent)}"))
    return msgs
