# Data profiling

This tool profiles exported data offline. It never connects to a source system. Someone with production access runs the generated queries and saves the results as files. The tool then reads those files and builds one profiling workbook per system.

## Setup

```bash
cd data-profiling
pip install -r requirements.txt        # pandas>=2, openpyxl, PyYAML (+ pytest for tests); Windows: see below
python -m pytest tests -q              # optional: end-to-end test on synthetic data
```

## Running on Windows (virtual desktop)

The tool is plain Python and runs the same on Windows. Commands below use PowerShell.

```powershell
python --version        # needs Python 3.10+
.\setup.bat             # creates .venv, installs requirements into it, runs the self-test
.\profiler.bat check    # always runs with .venv\Scripts\python.exe; no activation needed
```

* **Virtual environment:** `setup.bat` creates `.venv\` in the project folder (git-ignored) and is safe to re-run.
  `profiler.bat` uses it automatically. To work in it interactively:
  `.\.venv\Scripts\Activate.ps1` (if PowerShell blocks scripts, run
  `Set-ExecutionPolicy -Scope Process Bypass` first, which affects this window only), or use cmd: `.venv\Scripts\activate.bat`.
  To rebuild it from scratch, delete the `.venv` folder and run `setup.bat` again.
* **No internet on the VDI?** On a machine with internet, run (match the VDI's Python version, e.g. 312 for 3.12)
  `pip download -r requirements.txt -d wheels --platform win_amd64 --python-version 312 --only-binary=:all:`,
  copy the `wheels\` folder into the project, then run `setup.bat`, which installs from `wheels\` when that folder exists.
* **Launcher:** `profiler.bat check|queries|profile ...` runs from the project folder no matter where you call it.
  (A .bat avoids PowerShell's script execution policy.)
* **Workspace guard:**
  * this window only: `$env:PROFILING_REGION = "US"`
  * permanently for your user: `setx PROFILING_REGION US`, then open a new window.

  Only do this on the US-hosted desktop.
* **Paths:** keep forward slashes in `profiling.yaml` (`exports/salesforce/Account*.csv`); they work on Windows.
  Avoid putting the project deep inside OneDrive-synced folders (sync locks and the 260-character path limit).
* **Encodings:** CSVs are read as UTF-8, then cp1252 (what Excel's plain "CSV (Comma delimited)" saves on Windows).
  The object tab notes when a file wasn't UTF-8. Prefer "CSV UTF-8" when saving from Excel.
* **Excel:** close a workbook before re-running if it has the same name. Outputs are timestamped, so normally there's no clash.
  `.xls` (old Excel) inputs need `pip install xlrd`; `.xlsx` works out of the box.
* **Git:** `.gitattributes` keeps queries and code LF in the repo, so commits from Windows don't show whole-file
  line-ending diffs. Generated queries are always written as UTF-8 with LF.

## Workflow

| Step | Command / action | Result |
|---|---|---|
| 1. Configure | Edit `config/profiling.yaml`: systems, in-scope objects, sensitive-field rules, deferrals | |
| 2. Metadata queries | `python -m profiler queries` | `queries/<system>/<Object>.fields.soql`, `.picklists.soql` (Salesforce), `.columns.sql` (SQL) |
| 3. Export metadata | Run those queries (Inspector / Data Loader / SQL client) and save results in `metadata/<system>/` | Field names, types, picklist values. Contains no record data. |
| 4. Extraction queries | `python -m profiler queries` again | `queries/<system>/<Object>.soql/.sql` (allow-listed fields only) and `<Object>.count.*` |
| 5. Export data | Run the extraction and count queries in production. Save the exports to `exports/<system>/`. Put the count result in `count_query_result` and the UI record count in `ui_count`. | |
| 6. Check | `python -m profiler check` | Every core object has an export or a deferral reason |
| 7. Profile | `python -m profiler profile` (on the US-hosted workspace) | `output/<system>/<system>_data_profile_<timestamp>.xlsx` + `.json` |

Limit any command with `-s <system>` and/or `-o <object>` (both repeatable; object names are not case-sensitive and must match `name:` in the config).

## Working a few tables at a time (low disk space)

You don't need every export on disk at once:

```powershell
# 1. Export Clients and Orders only, then profile just those
.\profiler.bat profile -s opus -o Clients -o Orders
# 2. Check the workbook, then delete those exports to free space
Remove-Item exports\opus\Clients.csv, exports\opus\Orders.csv
# 3. Repeat for the next batch of tables
.\profiler.bat profile -s opus -o Policies -o Payments
# 4. When every table is done, build one workbook for the system
.\profiler.bat combine -s opus
```

* Each `profile` run saves its results (statistics only, no rows) as JSON in `output\<system>\`. `combine` takes the latest successful result for each table and writes `<system>_data_profile_combined_<timestamp>.xlsx`, with the tables in config order.
* Tables not profiled yet appear as **Not run**, and deferred tables as **Deferred**. Counts you add to the config later (`count_query_result`, `ui_count`) are picked up by `combine`.
* `check` treats a table as done if it was profiled earlier, even after its export is deleted.
* If you re-run a table after deleting its export, the run fails but the earlier good result is kept (with a note).
* To re-profile a table, export it again and run `profile -o <table>`; the newer result replaces the old one.
* Keep the `output\<system>\*.json` files until you've combined: they're the only record of tables whose exports you deleted.

NetSuite has no simple metadata query, so list in-scope NetSuite fields under `fields:` in the config. Steps 2–3 are skipped for NetSuite.

## Large tables

Very large CSV exports (millions of rows) are profiled in **chunked mode** so they fit in memory on a small VM. The results are exactly the same as in-memory profiling. Nothing is sampled or approximated.

```yaml
settings:
  chunked: auto          # auto | always | never
  memory_budget_mb: 2000 # memory the profiler may use for one table
  chunk_rows: 200000     # rows read per chunk
```

* **auto** (default) uses chunked mode when the export's size × the share of columns read × 10 is more than `memory_budget_mb`. **always** and **never** force a mode. To override one table, set `chunked: always` or `chunked: never` on that object.
* In chunked mode, the profiler reads the file in `chunk_rows` pieces and keeps a running value→count tally for each column. To keep high-cardinality columns (IDs, GUIDs, timestamps) within budget, it processes columns in groups and reads the file once per group. Groups are sized from the first 10,000 rows. If a group still outgrows the budget, it's split in two and re-read. More groups means more passes over the file, so a lower budget is slower but safer.
* The budget is approximate and comes on top of the memory Python itself needs, which is a few hundred MB. On an 8 GB VM, the default 2000 is a reasonable start. If the machine still runs short of memory, lower it.
* Type inference and the SSN/card detectors use the full value tally in both modes, so their results don't depend on the mode.
* Excel files (`.xlsx`) can't be read in chunks. They're always profiled in memory, with a note when chunked mode would have been used. Export large tables to CSV instead.
* Chunked objects get the note *Profiled in chunked mode: N column group(s), …-row chunks* on their tab, and the console shows progress for each column group.
* Splitting one table into several config objects with `include_only` (e.g. `OrderItems_part1` / `_part2`) isn't needed anymore.

## What the workbook contains

* **Summary**: one row per object, showing core flag, status (Profiled / Deferred / Failed) with reason, rows in export, count-query result, and UI count (yellow cells can be filled in later). It includes reconciliation formulas (*Match* / *MISMATCH (±n)* / *Pending*), fields profiled, excluded, and flagged, last-modified range, the share modified in the last 12 months, and the source files.
* **One tab per object** with three sections:
  * **Field statistics**: row count, null count and %, whitespace-only count, populated %, distinct count and %, min and max (numeric, date or lexical), min and max length, date min and max, format-pattern count and top patterns (`A`=upper, `a`=lower, `9`=digit), top values with counts, picklist values defined vs used, defined-but-unused, used-but-not-defined, and flags.
  * **Picklist / code-list usage**: count per value, plus whether each value is defined and active.
  * **Last-modified distribution**: records per month (or year) with cumulative %.
* **Excluded fields**: every field removed before extraction and the reason, plus fields kept by `allow_fields` despite matching a name pattern (status *Allowed (profiled)*, with the pattern). Names only.
* **Run info**: run time, config, repo commit, versions, settings, sensitive rules, and input files with SHA-256 hashes.

Flags include *Always empty*, *>95% null*, *Constant value*, *Unique (candidate key)*, *Mixed formats*, *values not in picklist definition*, *inactive picklist values still in use*, *future dates*, *dates before 1900*, *non-numeric values*, *unparseable dates*, *leading/trailing spaces*, and *values look like ssn/card_number*.

## Sensitive data controls

1. **Before extraction**, fields are removed from the generated queries if they match `exclude_fields`, `exclude_name_patterns`, or a Salesforce `SecurityClassification` in `exclude_security_classifications`. Because only allow-listed fields are queried, sensitive values never leave the system.
   `allow_fields` (per object) keeps a column that a name pattern matched by mistake, for example a row ID like `InvoiceTaxId` that matches `tax_?id`. It overrides name patterns only. A column listed in both `exclude_fields` and `allow_fields` stays excluded, with a warning. Security classifications and binary types still exclude the column. Allowed columns go into the generated query, still pass through the value detectors and `mask_values`, and are listed on the **Excluded fields** tab as *Allowed (profiled)* with the pattern they matched. They are not counted in *Fields excluded*. Names in `allow_fields` that aren't in the source get a "not found" note.
2. **On read**, if an export still contains an excluded column, the object **fails** by default (`on_excluded_columns: error`). With `skip`, the column is never loaded and a warning asks for the file to be replaced.
3. **Safety net**: if a profiled field's values look like SSNs or card numbers, the workbook masks its values and min/max and flags the field for review. `mask_values` hides values for fields you choose. Long-text fields are profiled by length only.
4. **Workspace guard**: `profile` refuses to run unless `PROFILING_REGION=US` (or whatever `workspace.require_env` says) is set. Set that variable only on the US-hosted workspace.
5. `exports/` and `output/` are git-ignored. Commit `config/`, `queries/`, `metadata/`, and the code, never data.

Review the **Excluded fields** tab with the data owner. Name patterns can also catch legitimate fields; to keep one, list it in the object's `allow_fields` rather than editing the global patterns.

## Acceptance-criteria mapping

| Criterion | How it is evidenced |
|---|---|
| Every core object profiled or deferred with a reason | `profiler check` exits non-zero otherwise; Summary shows status and reason |
| Record counts reconcile with the system UI | Summary reconciliation columns (export vs count query vs UI count) |
| No sensitive values extracted | Generated queries list only allowed fields; Excluded fields tab; excluded columns in an export fail the object; value detectors |
| Scripts re-run cleanly | Deterministic queries (no timestamps, clean git diffs); timestamped outputs; `pytest` suite reruns end to end |

## SQL Server via SSMS

* `sql/sqlserver_inventory.sql` lists tables with row counts, all columns, columns with sensitive-looking names, and candidate last-modified columns. It reads metadata only.
* Set `quote_identifiers: "[]"`, `null_values: ["", "NULL"]` and `type_map: {timestamp: binary}` on the system. SQL Server `timestamp` is a row version, not a date.
* Binary columns (varbinary, image, rowversion, geography...) are excluded automatically. `varchar(max)` / `nvarchar(max)` and columns wider than 4,000 characters are treated as long text, so they're profiled by length and their values aren't shown.
* SSMS settings (Tools > Options > Query Results > SQL Server > Results to Grid). Open a new query window after changing them:
  * tick **Include column headers when copying or saving the results**
  * tick **Quote strings containing list separators when saving .csv results**
  * set **Maximum Characters Retrieved > Non XML data** to 65535
* Save results with right-click on the grid > **Save Results As... > CSV**. UTF-8, cp1252 and UTF-16 files are all read correctly.
* For large tables (hundreds of thousands of rows or more), use **Tasks > Export Data** (Flat File destination, text qualifier `"`) instead of the grid.

## Export tips

* **Data Loader** uppercases column headers. Matching is case-insensitive, so that's fine. Split files can be matched with a glob (`Account*.csv`).
* **Salesforce Inspector**: export the `fields.soql` result as CSV for `metadata:` and the `picklists.soql` result for `picklist_file:`.
* **SQL exports**: if the client writes `NULL` for nulls, keep `null_values: ["", "NULL"]`. Excel (`.xlsx`) exports work too (use `sheet:` if it's not the first sheet).
* Large tables: the tool loads one object's allowed columns into memory, which is fine for a few million rows on a normal laptop. For bigger tables, export with a `where:` filter or split the files.

## Layout

```
config/profiling.yaml     systems, objects, sensitive rules, deferrals, counts
profiler/                 engine (inputs, safety, stats, queries, workbook, CLI)
queries/<system>/         generated queries (commit these)
metadata/<system>/        metadata exports (commit; no record data)
exports/<system>/         data exports (git-ignored)
output/<system>/          workbooks + JSON (git-ignored)
tests/                    synthetic data generator, test config, pytest suite
```
