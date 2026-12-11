"""Profiles each configured object from its export file(s)."""
from __future__ import annotations

import time
from datetime import datetime, timezone

import pandas as pd

from . import inputs, model as M, queries, safety, stats
from .config import ConfigError, chunked_mode, resolve_path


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


# ---------------------------------------------------------------- large tables (chunked mode)
MB = 1024 * 1024
INMEM_BYTES_PER_FILE_BYTE = 10   # rough in-memory cost per byte of export read (pandas strings + copies)
MAP_BYTES_PER_VALUE = 120        # per distinct value in a value->count map, on top of its length
CHUNK_BYTES_PER_CELL = 200       # per cell of a chunk while it is processed (string objects + copies)
SAMPLE_ROWS = 10_000             # rows read to estimate each column's distinct ratio and length
PROGRESS_SECONDS = 10


def _choose_mode(st: dict, obj_cfg: dict, files: list, n_read: int, n_header: int) -> tuple[bool, list[str]]:
    """(use chunked mode?, notes). auto = chunked when the in-memory estimate exceeds the budget."""
    if obj_cfg.get("chunked") is not None:
        mode = chunked_mode(obj_cfg["chunked"], f"{obj_cfg['name']}: chunked")
    else:
        mode = chunked_mode(st.get("chunked", "auto"), "settings.chunked")
    size = sum(f.stat().st_size for f in files)
    estimate = size * n_read / max(n_header, 1) * INMEM_BYTES_PER_FILE_BYTE
    want = mode == "always" or (mode == "auto" and estimate > float(st["memory_budget_mb"]) * MB)
    if want and any(inputs.is_excel(f) for f in files):
        return False, [f"Excel exports can't be read in chunks, so this table was profiled in memory "
                       f"({size / MB:,.1f} MB of files). For large tables, export to CSV instead."]
    return want, []


def _estimate_columns(files: list, cols: list[str], chunk_rows: int) -> tuple[dict, dict]:
    """Estimated peak bytes per column in chunked mode, and average value length per column."""
    sample = inputs.read_sample(files[0], cols, SAMPLE_ROWS)
    by_lower = {c.lower(): c for c in sample.columns}
    rows_est = max(sum(inputs.count_lines(f) for f in files), 1)
    per_chunk = min(chunk_rows, rows_est)
    cost, avg_len = {}, {}
    for c in cols:
        s = sample[by_lower[c.lower()]] if c.lower() in by_lower else pd.Series([], dtype=str)
        s = s[s.str.strip() != ""]
        avg = float(s.str.len().mean()) if len(s) else 8.0
        ratio = s.nunique() / len(s) if len(s) else 1.0
        avg_len[c] = avg
        cost[c] = rows_est * ratio * (avg + MAP_BYTES_PER_VALUE) + per_chunk * (avg + CHUNK_BYTES_PER_CELL)
    return cost, avg_len


def _pack(cols: list[str], cost: dict, budget: float) -> list[list[str]]:
    """Consecutive columns into groups whose estimated cost fits the budget (at least one column each)."""
    groups, cur, used = [], [], 0.0
    for c in cols:
        if cur and used + cost[c] > budget:
            groups.append(cur)
            cur, used = [], 0.0
        cur.append(c)
        used += cost[c]
    if cur:
        groups.append(cur)
    return groups


def _profile_chunked(files, cols, metas, null_values, st, allowed, where, label, finish
                     ) -> tuple[int, int, list[str]]:
    """Read the export once per column group, in row chunks; finalize each group before the next.

    If a group's value maps outgrow memory_budget_mb while it is read (the sample estimate was
    too low), the group is split in two and re-read from the start, so results stay exact.
    Returns (rows, column groups processed, notes).
    """
    budget = float(st["memory_budget_mb"]) * MB
    chunk_rows = int(st["chunk_rows"])
    cost, avg_len = _estimate_columns(files, cols, chunk_rows)
    queue = _pack(cols, cost, budget)
    notes: list[str] = []
    big: list[str] = []
    done = rows = 0
    while queue:
        group = queue.pop(0)
        accs = {c: stats.FieldAccumulator(metas[c]) for c in group}
        rows, split, last = 0, False, time.time()
        chunks = inputs.iter_chunks(files, group, null_values, chunk_rows)
        try:
            for chunk in chunks:
                safety.assert_columns(chunk.columns, allowed, where)
                for c in group:
                    accs[c].update(chunk[c])
                rows += len(chunk)
                held = sum(a.distinct_entries() * (avg_len[c] + MAP_BYTES_PER_VALUE) for c, a in accs.items())
                if held > budget and len(group) > 1:
                    half = len(group) // 2
                    queue[:0] = [group[:half], group[half:]]
                    split = True
                    break
                if time.time() - last >= PROGRESS_SECONDS:
                    print(f"    {label}: column group {done + 1}/{done + 1 + len(queue)}, "
                          f"{rows:,} rows read", flush=True)
                    last = time.time()
        finally:
            chunks.close()
        if split:
            print(f"    {label}: column group {done + 1} outgrew memory_budget_mb; "
                  "splitting it and re-reading", flush=True)
            continue
        big += [c for c, a in accs.items() if a.distinct_entries() * (avg_len[c] + MAP_BYTES_PER_VALUE) > budget]
        done += 1
        print(f"    {label}: column group {done}/{done + len(queue)} done "
              f"({len(group)} column(s), {rows:,} rows)", flush=True)
        finish(accs, rows)
    if big:
        notes.append(f"{len(big)} column(s) on their own held more distinct values than memory_budget_mb allows "
                     f"and were profiled anyway (one column can't be split further): "
                     f"{', '.join(big[:15])}{' …' if len(big) > 15 else ''}.")
    return rows, done, notes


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
        cols = [lower[f.name.lower()] for f in present]            # column names as in the export
        metas = dict(zip(cols, present))
        where = f"{system}.{res.object}"
        detectors = cfg["sensitive"].get("value_detectors") or []
        lm = stats.find_last_modified(cols, obj_cfg.get("last_modified_field"))
        finished: dict[str, tuple[dict, list[dict]]] = {}
        lm_counts: dict[str, int] = {}

        def finish(accs: dict[str, stats.FieldAccumulator], rows: int) -> None:
            """Finalize a set of columns and drop their value maps."""
            nonlocal lm_counts
            res.profiled_rows = rows
            for col, acc in accs.items():
                finished[col] = acc.finalize(st, detectors, now)
                if col == lm:
                    lm_counts = acc.raw_value_counts()

        chunked, notes = _choose_mode(st, obj_cfg, files, len(cols), len(header))
        res.warnings += notes
        if chunked:
            res.profile_mode = "chunked"
            res.profiled_rows, n_groups, notes = _profile_chunked(
                files, cols, metas, null_values, st, allowed, where, res.object, finish)
            res.warnings += notes
            res.warnings.append(f"Profiled in chunked mode: {n_groups} column group(s), "
                                f"{int(st['chunk_rows']):,}-row chunks.")
        else:   # the whole table as a single chunk, through the same accumulator
            res.profile_mode = "in-memory"
            df = inputs.read_columns(files, cols, sheet, null_values)
            safety.assert_columns(df.columns, allowed, where)
            res.profiled_rows = len(df)
            for col in cols:
                acc = stats.FieldAccumulator(metas[col])
                acc.update(df[col])
                finish({col: acc}, len(df))
            del df

        for col in cols:
            row, picks = finished[col]
            row["Field"] = metas[col].name
            res.fields.append(row)
            res.picklists += picks

        if lm:
            res.last_modified_field = lm
            res.last_modified, res.recent_share = stats.last_modified_from_counts(
                lm_counts, st["last_modified_bucket"], now)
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
