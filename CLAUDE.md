# CLAUDE.md

Guidance for Claude Code when working in this folder.

## What this is

An offline data-profiling tool. It takes **exported** query results (CSV/XLSX) from several source systems — Salesforce, NetSuite, and SQL-based systems (OPUS, Track, Neo) — and produces one Excel profiling workbook per system: a Summary tab, one tab per object with field-level statistics, an Excluded fields tab, and a Run info tab. It also generates the extraction / count / metadata queries that someone with production access runs by hand.

Task it serves: measure the actual content and shape of data in each in-scope system. Acceptance criteria:
- every core object is profiled, or deferred with a stated reason
- record counts reconcile with the system UI
- no sensitive values are extracted
- scripts re-run cleanly

## Hard constraints (do not break these)

- **No connections to source systems.** We only have production access, so nothing in this code may connect to Salesforce, NetSuite or any database. All input is files. Don't add API clients, ODBC drivers, or credentials handling unless the user explicitly asks.
- **Sensitive fields must never be extracted or shown.** Exclusion happens *before* query generation (`safety.split_fields`). Per-object `allow_fields` may override **name-pattern** matches only — never `exclude_fields` (stays excluded + warning), security classifications, or binary types; allowed columns still go through value detectors and `mask_values`. Generated queries list allowed fields explicitly — never `SELECT *` / `FIELDS(ALL)`. Excluded columns found in an export fail the object by default. Don't weaken these defaults.
- **Profiling runs only in the US-hosted workspace.** `profile` checks `workspace.require_env` (default `PROFILING_REGION=US`). Keep the guard.
- **Never commit data.** `exports/`, `output/`, `tests/samples/`, `tests/output/` are git-ignored. Workbooks contain top values, so they're treated as data too.
- Generated queries must stay **deterministic** (no timestamps/comments; SOQL doesn't support comments anyway) so git diffs show only real changes.
- Don't assume the in-scope systems belong to a specific company; keep config examples generic.

## Target environment

The tool runs on a **Windows virtual desktop** (US-hosted), usually without admin rights and possibly without internet. Keep it Windows-safe:
- All text I/O uses explicit encodings: config read as UTF-8, CSVs via `inputs.detect_encoding` (utf-8-sig then cp1252, from `settings.csv_encodings`), generated queries via `queries.write_text` (UTF-8, LF). Never use bare `open()`/`write_text()` without an encoding.
- Use `pathlib`; config paths use forward slashes and are resolved relative to the repo folder.
- Console output must not crash on non-ASCII (`main` reconfigures stdout/stderr with `errors="replace"`).
- Dependencies live in a project venv: `setup.bat` creates `.venv\` (or installs offline from `wheels\` if present) and runs the tests. `profiler.bat` runs `.venv\Scripts\python.exe` directly (no activation), falling back to `py -3` / `python`. Keep both .bat files CRLF (`.gitattributes`). `.venv/` and `wheels/` are git-ignored.
- Don't add dependencies that need compilers or admin installs.
- A workbook open in Excel can't be overwritten; `workbook.write` turns that into a clear error.

## Commands

Run from this folder (`data-profiling/`):

```bash
pip install -r requirements.txt
python -m profiler check   -c config/profiling.yaml            # core objects have export or deferral?
python -m profiler queries -c config/profiling.yaml            # writes queries/<system>/...
PROFILING_REGION=US python -m profiler profile -c config/profiling.yaml [-s system] [-o Object]
python -m profiler combine -c config/profiling.yaml [-s system]   # one workbook from earlier runs
python -m pytest tests -q                                      # end-to-end tests on synthetic data
```

On Windows: `setup.bat` once, then `profiler.bat <command> ...` and `$env:PROFILING_REGION = "US"` (or `setx PROFILING_REGION US`).

Exit codes: 0 ok, 1 some object failed / core object missing, 2 config or workspace error.

## Layout

```
profiler/
  __main__.py   CLI: check | queries | profile; writes workbook + JSON, Run info
  config.py     YAML load, defaults (settings, sensitive), path resolution (relative to repo folder)
  model.py      FieldMeta, PicklistValue, ExcludedField, ObjectResult; normalised type constants
  inputs.py     reads metadata files (FieldDefinition / INFORMATION_SCHEMA / generic), picklist files,
                data exports (header-only read first, then usecols = allowed fields), type mapping
  safety.py     workspace guard, field exclusion, column assertion, value detectors (SSN, Luhn card)
  stats.py      FieldAccumulator (per-chunk update + finalize) for per-field stats, patterns, type
                inference, picklist usage; last-modified distribution from value counts
  queries.py    builds SOQL / SuiteQL / SQL extraction, count, and metadata queries
  results.py    reads earlier run JSONs back; latest result per object for `combine` and `check`
  runner.py     profile_object (never raises; failures become status=Failed), chunked mode
                (mode choice, column groups, re-split on overflow), generate_queries
  workbook.py   openpyxl writer; Summary reconciliation uses Excel formulas (UI count is a yellow input cell)
config/profiling.yaml   real config (placeholders until the in-scope list is agreed)
queries/ metadata/      committed; exports/ output/ git-ignored
sql/                    hand-written helper SQL (SQL Server inventory; metadata only)
tests/                  make_sample_data.py (fake data), sample_config.yaml, test_profiler.py
```

## Key behaviours

- Exports are read with `dtype=str`, so patterns reflect the original formatting; numbers/dates are parsed in `stats.py`. Parsed dates outside years 1–9999 (e.g. `-2`) count as unparseable instead of failing the table.
- Column matching is case-insensitive (Data Loader uppercases headers). Multiple files per object via glob are concatenated; their headers must match.
- `null_values` (per system or in settings) are treated as null; whitespace-only values are counted separately as blanks.
- Field type comes from metadata when available (`map_type` in `inputs.py`), otherwise it's inferred (`infer_type`) and labelled "(inferred)". Low-cardinality unknown fields become code lists.
- Large tables: `settings.chunked` (auto|always|never, per-object `chunked:` override), `memory_budget_mb`, `chunk_rows`. All stats come from `stats.FieldAccumulator`: an exact value->count map in first-appearance order, sorted at finalize with a stable sort (same order as `value_counts()`). In-memory mode is the same accumulator fed one chunk, so the two modes give identical results — keep it that way (any new statistic must be computable from the accumulator state, and be added to the equivalence tests). Chunked mode reads CSVs once per column group (`inputs.iter_chunks`, usecols = allowed columns only); a group that outgrows the budget is split and re-read. Excel is always in-memory (note added).
- Patterns are computed on distinct values weighted by count (exact and fast). Long text is bucketed by length and its values are never shown.
- Values are masked (top values, min/max) for long text, `mask_values` fields, and fields where value detectors fire.
- Last-modified field: `last_modified_field` in config, else auto-detected from common names (`stats.LAST_MOD_CANDIDATES`).
- `type_map` (per system) overrides type mapping, e.g. SQL Server `timestamp` → `binary`. Binary-typed fields are excluded in `safety.split_fields`. Metadata with `CHARACTER_MAXIMUM_LENGTH` -1 or >4000 becomes long text. UTF-16 files are detected by BOM.
- Partial runs: `profile -o A -o B` writes a per-run workbook + JSON. `combine` (results.py) rebuilds one workbook per system from the latest result of each object across all run JSONs: a Profiled result beats a later Failed one, unknown objects are ignored, never-run objects become status "Not run", and count_query_result/ui_count come from the current config. This lets users delete exports after profiling to save disk space. Output names never overwrite: `_unique_name` adds `_02`, `_03`...
- `allow_fields` overrides are stored in `ObjectResult.allowed` (not `excluded`), so they don't count as "Fields excluded"; the Excluded fields tab lists them with status "Allowed (profiled)" and the matched pattern. `results.from_dict` defaults `allowed` to empty for older run JSONs.
- `-o` names are matched case-insensitively; unknown names are an error (exit 2).
- Reconciliation: `count_query_result` and `ui_count` come from config; the Summary formulas compare them with rows in export.

## Conventions

- Python 3.10+, pandas, openpyxl, PyYAML only. Keep dependencies minimal; the workspace may not allow installs.
- One bad object must not stop a run — catch in `runner.profile_object` and report status=Failed with a short reason (no data values in messages).
- Add a test in `tests/test_profiler.py` for every behaviour change; extend `make_sample_data.py` with fake data only.
- When adding a field statistic, add it to `stats.profile_field` and to `FIELD_COLS` (and `PCT_COLS`/`INT_COLS` if numeric) in `workbook.py`.

## Possible next steps

- Fill `config/profiling.yaml` with the agreed in-scope objects and sensitive rules; replace placeholder systems.
- NetSuite: add metadata support if a usable field export is found (currently fields are listed in config).
- Optional: per-run diff report comparing two JSON outputs.
