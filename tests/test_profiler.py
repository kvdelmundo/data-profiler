"""End-to-end tests on synthetic data. Run from the repo folder:  python -m pytest tests -q"""
from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

import pandas as pd
import pytest
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from profiler.__main__ import main  # noqa: E402
import make_sample_data  # noqa: E402

CFG = str(ROOT / "tests" / "sample_config.yaml")
OUT = ROOT / "tests" / "output"


@pytest.fixture(scope="module", autouse=True)
def samples():
    shutil.rmtree(OUT, ignore_errors=True)
    make_sample_data.main(ROOT / "tests" / "samples")
    yield


def _results(system):
    f = sorted((OUT / system).glob("*.json"))[-1]
    return {r["object"]: r for r in json.loads(f.read_text())}


def _workbook_text(system) -> str:
    wb = load_workbook(sorted((OUT / system).glob("*.xlsx"))[-1])
    return "\n".join(str(c.value) for ws in wb for row in ws.iter_rows() for c in row if c.value is not None)


def test_refuses_outside_workspace(monkeypatch):
    monkeypatch.delenv("PROFILING_REGION", raising=False)
    assert main(["profile", "-c", CFG]) == 2


def test_profile_runs_and_reruns_cleanly(monkeypatch):
    monkeypatch.setenv("PROFILING_REGION", "US")
    # exit 1 only because the deliberately bad export fails; everything else profiles
    assert main(["profile", "-c", CFG]) == 1
    assert main(["profile", "-c", CFG, "-s", "salesforce", "-s", "netsuite"]) == 0
    assert main(["profile", "-c", CFG, "-s", "salesforce", "-s", "netsuite"]) == 0
    sf = _results("salesforce")
    assert sf["Account"]["status"] == "Profiled" and sf["Account"]["profiled_rows"] == 1200
    assert sf["Opportunity"]["status"] == "Deferred" and sf["Opportunity"]["reason"]


def test_every_core_object_profiled_or_deferred():
    assert main(["check", "-c", CFG]) == 0


def test_no_sensitive_values_in_output():
    raw = pd.read_csv(ROOT / "tests/samples/salesforce/Contact_part1.csv", dtype=str)
    ssns = set(raw["SSN__c"])
    acct = pd.read_csv(ROOT / "tests/samples/salesforce/Account_extract.csv", dtype=str)
    tax = set(acct["TAX_ID__C"])
    pol = pd.read_excel(ROOT / "tests/samples/opus/policy.xlsx", dtype=str)
    cards = set(pol["payment_ref"])
    for system in ("salesforce", "opus"):
        text = _workbook_text(system) + (OUT / system).glob("*.json").__next__().read_text()
        for v in ssns | tax | cards:
            assert v not in text, f"sensitive value leaked into {system} output"
    assert not re.search(r"\b\d{3}-\d{2}-\d{4}\b", _workbook_text("salesforce"))


def test_excluded_column_in_export_is_rejected_by_default():
    opus = _results("opus")
    assert opus["account_bad_export"]["status"] == "Failed"
    assert "Tax_ID__c" in opus["account_bad_export"]["reason"]


def test_field_stats():
    acct = {f["Field"]: f for f in _results("salesforce")["Account"]["fields"]}
    assert acct["Legacy_Code__c"]["% Null"] == 1.0
    assert "Mixed formats" in acct["Phone"]["Flags"]
    assert "inactive picklist" in acct["Type"]["Flags"]
    assert "Legacy-Finance" in acct["Industry"]["Used but not defined"]
    assert "Manufacturing" in acct["Industry"]["Defined but unused"]
    assert acct["Description"]["Top values"].startswith("(long text")
    ns = {f["Field"]: f for f in _results("netsuite")["customer"]["fields"]}
    assert "future dates" in ns["lastmodifieddate"]["Flags"]
    opus = {f["Field"]: f for f in _results("opus")["policy"]["fields"]}
    assert opus["payment_ref"]["Top values"] == "(masked)" and opus["payment_ref"]["Min"] is None
    assert opus["premium_amt"]["Null count"] > 0          # NULL tokens counted as null


def test_queries_are_deterministic():
    assert main(["queries", "-c", CFG]) == 0
    q = OUT / "queries" / "salesforce" / "Account.soql"
    first = q.read_text()
    assert "Tax_ID__c" not in first and "Industry" in first
    assert main(["queries", "-c", CFG]) == 0
    assert q.read_text() == first


def test_inspector_metadata_and_picklist_file():
    c = _results("salesforce")["Contact"]
    f = {x["Field"]: x for x in c["fields"]}
    assert f["LastName"]["Type"] == "Text(80)"
    assert f["LeadSource"]["Picklist values defined"] == 5
    assert "Phone Inquiry" in f["LeadSource"]["Defined but unused"]
    assert "inactive picklist" in f["LeadSource"]["Flags"]      # Partner is inactive but used
    assert {e["name"] for e in c["excluded"]} >= {"SSN__c", "Birthdate"}


def test_windows_cp1252_csv_is_read():
    r = _results("salesforce")["Region__c"]
    assert r["status"] == "Profiled"
    names = {f["Field"]: f for f in r["fields"]}["Name"]
    assert "Café Norte" in names["Top values"]
    assert any("cp1252" in w for w in r["warnings"])


def test_generated_queries_use_lf_line_endings():
    main(["queries", "-c", CFG])
    for q in (OUT / "queries").rglob("*.*"):
        assert b"\r\n" not in q.read_bytes(), q


def test_sql_server_ssms_export():
    r = _results("opus")["claim"]
    assert r["status"] == "Profiled" and r["profiled_rows"] == 300
    ex = {e["name"]: e["reason"] for e in r["excluded"]}
    assert "Binary" in ex["row_ver"] and "Binary" in ex["scan_img"]
    f = {x["Field"]: x for x in r["fields"]}
    assert f["adjuster_notes"]["Top values"].startswith("(long text")      # nvarchar(max)
    assert f["claim_amt"]["Null count"] > 0                                  # NULL token
    assert f["modified_on"]["Date max"]                                      # datetime2 parsed
    q = (OUT / "queries" / "opus" / "claim.sql").read_text()
    assert "[row_ver]" not in q and "[scan_img]" not in q and "FROM [dbo].[claim]" in q


def test_table_by_table_then_combine(monkeypatch, tmp_path):
    """Profile a few tables per run, delete their exports, then build one combined workbook."""
    import yaml
    monkeypatch.setenv("PROFILING_REGION", "US")
    cfg = yaml.safe_load((ROOT / "tests" / "sample_config.yaml").read_text(encoding="utf-8"))
    cfg["workspace"]["output_dir"] = "tests/output/partial"
    # work on a copy of the exports so deleting them doesn't affect other tests
    work = ROOT / "tests" / "output" / "partial_exports"
    shutil.rmtree(work, ignore_errors=True)
    shutil.copytree(ROOT / "tests" / "samples" / "opus", work)
    for o in cfg["systems"]["opus"]["objects"]:
        if o["name"] in ("policy", "claim"):
            o["file"] = str(work / Path(o["file"]).name)
    cfg_path = ROOT / "tests" / "output" / "partial_config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    # keep the repo-relative base: config must sit one folder below the repo
    cfg_path = ROOT / "tests" / "partial_config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    c = str(cfg_path)
    try:
        assert main(["profile", "-c", c, "-s", "opus", "-o", "nope"]) == 2          # unknown name
        assert main(["profile", "-c", c, "-s", "opus", "-o", "POLICY"]) == 0         # case-insensitive
        (work / "policy.xlsx").unlink()                                             # free the space
        assert main(["profile", "-c", c, "-s", "opus", "-o", "claim"]) == 0
        (work / "claim.csv").unlink()
        assert main(["profile", "-c", c, "-s", "opus", "-o", "policy"]) == 1         # oops, re-run: fails
        assert main(["check", "-c", c, "-s", "opus"]) == 0                           # earlier profiles count
        assert main(["combine", "-c", c, "-s", "opus"]) == 0
        out = ROOT / "tests" / "output" / "partial" / "opus"
        wb = load_workbook(sorted(out.glob("*_combined_*.xlsx"))[-1])
        rows = {r[1]: r for r in wb["Summary"].iter_rows(min_row=5, values_only=True) if r[1]}
        assert rows["policy"][3] == "Profiled" and rows["claim"][3] == "Profiled"
        assert rows["account_bad_export"][3] == "Not run"
        assert "policy" in wb.sheetnames and "claim" in wb.sheetnames
        assert rows["claim"][6] == 300                                               # count from config
    finally:
        cfg_path.unlink(missing_ok=True)


# ---------------------------------------------------------------- allow_fields
def test_allow_fields_profiles_pattern_false_alarm():
    r = _results("opus")["invoice_taxes"]
    assert r["status"] == "Profiled", r["reason"]
    f = {x["Field"]: x for x in r["fields"]}
    assert "InvoiceTaxId" in f and "OldTaxIdNo" in f
    allowed = {a["name"]: a["reason"] for a in r["allowed"]}
    assert allowed["InvoiceTaxId"] == "Allowed by allow_fields (matched pattern: (?i)tax_?id)"
    assert "InvoiceTaxId" not in {e["name"] for e in r["excluded"]}
    # typo in allow_fields is noted, like exclude_fields typos
    assert {"name": "nosuchcol", "reason": "Listed in allow_fields but not found in source"} in r["excluded"]


def test_allowed_field_still_runs_value_detectors():
    f = {x["Field"]: x for x in _results("opus")["invoice_taxes"]["fields"]}
    assert f["OldTaxIdNo"]["Top values"] == "(masked)" and f["OldTaxIdNo"]["Min"] is None
    assert "ssn" in f["OldTaxIdNo"]["Flags"]
    raw = pd.read_csv(ROOT / "tests/samples/opus/invoice_taxes.csv", dtype=str)
    text = _workbook_text("opus")
    assert not any(v in text for v in raw["OldTaxIdNo"])


def test_pattern_match_without_allow_fields_still_fails():
    r = _results("opus")["invoice_taxes_no_allow"]
    assert r["status"] == "Failed" and "InvoiceTaxId" in r["reason"] and "OldTaxIdNo" in r["reason"]
    assert r["allowed"] == []


def test_exclude_fields_wins_over_allow_fields():
    r = _results("opus")["invoice_taxes_both"]
    assert r["status"] == "Profiled"
    assert "InvoiceTaxId" not in {x["Field"] for x in r["fields"]}
    assert {e["name"]: e["reason"] for e in r["excluded"]}["InvoiceTaxId"] == "Listed in exclude_fields"
    assert [a["name"] for a in r["allowed"]] == ["OldTaxIdNo"]
    assert any("both exclude_fields and allow_fields" in w for w in r["warnings"])


def test_allow_fields_does_not_override_security_classification():
    r = _results("opus")["account_allow_restricted"]
    assert r["status"] == "Failed" and "Tax_ID__c" in r["reason"]
    assert {e["name"]: e["reason"] for e in r["excluded"]}["Tax_ID__c"] == "Security classification: Restricted"
    assert r["allowed"] == []


def test_allowed_fields_in_query_and_workbook():
    assert main(["queries", "-c", CFG]) == 0
    q = (OUT / "queries" / "opus" / "invoice_taxes.sql").read_text()
    assert "[InvoiceTaxId]" in q and "[OldTaxIdNo]" in q and "FROM [dbo].[InvoiceTaxes]" in q
    q = (OUT / "queries" / "opus" / "invoice_taxes_no_allow.sql").read_text()
    assert "InvoiceTaxId" not in q and "OldTaxIdNo" not in q
    q = (OUT / "queries" / "opus" / "invoice_taxes_both.sql").read_text()
    assert "InvoiceTaxId" not in q and "[OldTaxIdNo]" in q

    wb = load_workbook(sorted((OUT / "opus").glob("*.xlsx"))[-1])
    ex = list(wb["Excluded fields"].iter_rows(min_row=3, values_only=True))
    assert ex[0] == ("Object", "Field", "Status", "Reason")
    assert ("invoice_taxes", "InvoiceTaxId", "Allowed (profiled)",
            "Allowed by allow_fields (matched pattern: (?i)tax_?id)") in ex
    assert ("invoice_taxes_both", "InvoiceTaxId", "Excluded", "Listed in exclude_fields") in ex
    hdr = [c.value for c in wb["Summary"][4]]
    rows = {r[1]: r for r in wb["Summary"].iter_rows(min_row=5, values_only=True) if r[1]}
    assert rows["invoice_taxes"][hdr.index("Fields excluded")] is None          # allowed ones not counted
    assert rows["invoice_taxes"][hdr.index("Fields profiled")] == 5
    assert rows["invoice_taxes_both"][hdr.index("Fields excluded")] == 1


def test_old_run_json_without_allowed_still_loads():
    from profiler.results import from_dict
    r = from_dict({"system": "opus", "object": "x", "core": False, "status": "Profiled",
                   "excluded": [{"name": "a", "reason": "Listed in exclude_fields"}]})
    assert r.allowed == [] and r.excluded[0].name == "a"


# ---------------------------------------------------------------- chunked (large-table) mode
from copy import deepcopy  # noqa: E402
from datetime import datetime as _dt, timezone as _tz  # noqa: E402

from profiler import config as _config, runner  # noqa: E402

NOW = _dt(2026, 12, 1, tzinfo=_tz.utc)
COMPARED = ("status", "reason", "profiled_rows", "fields", "picklists", "last_modified",
            "last_modified_field", "recent_share", "excluded", "allowed")


def _profile(name, system="opus", **settings):
    cfg = _config.load(CFG)
    cfg = deepcopy(cfg)
    cfg["settings"].update(settings)
    sys_cfg = cfg["systems"][system]
    obj = next(o for o in sys_cfg["objects"] if o["name"] == name)
    return runner.profile_object(cfg, system, sys_cfg, obj, NOW)


def _same(a, b):
    from dataclasses import asdict
    da, db = asdict(a), asdict(b)
    for k in COMPARED:
        assert da[k] == db[k], f"{a.object}: '{k}' differs between in-memory and chunked mode"


def _csv_objects():
    cfg = _config.load(CFG)
    for sname, s in cfg["systems"].items():
        for o in s["objects"]:
            if not o.get("deferred") and not str(o.get("file", "")).endswith(".xlsx"):
                yield sname, o["name"]


@pytest.mark.parametrize("system,name", list(_csv_objects()))
def test_chunked_matches_in_memory(system, name):
    mem = _profile(name, system, chunked="never")
    chk = _profile(name, system, chunked="always", chunk_rows=7, memory_budget_mb=0.001)
    if mem.status == "Profiled":
        assert mem.profile_mode == "in-memory" and chk.profile_mode == "chunked"
        assert any(w.startswith("Profiled in chunked mode") for w in chk.warnings)
    _same(mem, chk)


def test_equivalence_table_covers_the_hard_cases():
    r = _profile("order_items", chunked="always", chunk_rows=7, memory_budget_mb=0.001)
    assert r.status == "Profiled" and r.profiled_rows == 1400
    f = {x["Field"]: x for x in r.fields}
    assert f["OrderItemId"]["Distinct count"] == 1400                     # high cardinality
    assert f["Notes"]["Top values"].startswith("(long text")
    assert f["StatusCode"]["Null count"] > 0 and f["StatusCode"]["Blank (whitespace) count"] > 0
    assert "purple" in f["Tags"]["Used but not defined"]                    # multi-select split
    assert "unparseable dates" in f["ShipDate"]["Flags"] and "future dates" in f["ShipDate"]["Flags"]
    assert "non-numeric" in f["Qty"]["Flags"]
    assert "(inferred)" in f["Channel"]["Type"]
    assert r.last_modified and r.last_modified[-1]["Period"] == "(unparseable)" and r.recent_share is not None
    note = next(w for w in r.warnings if w.startswith("Profiled in chunked mode"))
    assert note == "Profiled in chunked mode: 10 column group(s), 7-row chunks."   # one group per column


def test_chunked_regroups_when_estimate_is_too_low(monkeypatch):
    """A group whose maps outgrow the budget is split and re-read; results stay identical."""
    monkeypatch.setattr(runner, "_estimate_columns",
                        lambda files, cols, chunk_rows: ({c: 0 for c in cols}, {c: 8.0 for c in cols}))
    mem = _profile("order_items", chunked="never")
    chk = _profile("order_items", chunked="always", chunk_rows=50, memory_budget_mb=0.01)
    _same(mem, chk)
    groups = int(re.search(r"(\d+) column group", " ".join(chk.warnings)).group(1))
    assert 1 < groups <= 10


def test_auto_mode_uses_file_size():
    big = _profile("order_items", chunked="auto", memory_budget_mb=0.5)     # ~400 KB of CSV x 10 > 0.5 MB
    small = _profile("invoice_taxes", chunked="auto", memory_budget_mb=0.5)
    assert big.profile_mode == "chunked" and small.profile_mode == "in-memory"
    per_object = _config.load(CFG)
    assert runner._choose_mode({**per_object["settings"], "memory_budget_mb": 0.5},
                               {"name": "x", "chunked": "never"}, [], 1, 1) == (False, [])


def test_excel_input_falls_back_to_in_memory():
    mem = _profile("policy", chunked="never")
    chk = _profile("policy", chunked="always", chunk_rows=7, memory_budget_mb=0.001)
    assert chk.profile_mode == "in-memory"
    assert any("Excel exports can't be read in chunks" in w for w in chk.warnings)
    _same(mem, chk)


def test_invalid_chunked_setting():
    r = runner.profile_object(_config.load(CFG), "opus", {"null_values": ["NULL"]},
                              {"name": "order_items", "file": "tests/samples/opus/order_items_part*.csv",
                               "chunked": "sometimes"}, NOW)
    assert r.status == "Failed" and "chunked" in r.reason


def test_old_run_json_without_profile_mode_loads():
    from profiler.results import from_dict
    assert from_dict({"system": "opus", "object": "x", "core": False, "status": "Profiled"}).profile_mode == ""


_POOL = ["", " ", "  ", "NULL", "a", "A", " a", "a ", "b;c", "c; b", ";", "x\ny", 'quote"d', "comma,here",
         "1", "1.5", "-2", "1,200", "1e3", "abc", "2024-01-02", "01/02/2024 10:00 PM", "2099-12-31",
         "1800-01-01", "2024-02-30", "Café", "ü" * 300, "T", "false", "yes", "123-45-6789", "4111111111111111"]


@pytest.mark.parametrize("seed", range(40))
def test_chunked_matches_in_memory_random_data(seed, tmp_path):
    """Messy random exports (encodings, split files, multi-line values, odd dates/numbers, masks,
    include_only, null tokens) give identical results with random chunk sizes and budgets."""
    import csv
    import random
    R = random.Random(seed)
    cols = [f"c{i}" for i in range(R.randint(1, 6))] + (["LastModifiedDate"] if R.random() < .6 else [])
    style = {c: R.choice(["pool", "unique", "date", "num", "low"]) for c in cols}

    def val(c, i):
        s = style[c]
        if s == "unique":
            return f"id{i:06d}" if R.random() > .1 else R.choice(_POOL)
        if s == "date":
            return R.choice([f"20{R.randint(10, 30)}-{R.randint(1, 12):02d}-{R.randint(1, 28):02d}", R.choice(_POOL)])
        if s == "num":
            return R.choice([str(R.randint(-9, 9999)), f"{R.uniform(0, 9):.3f}", R.choice(_POOL)])
        return R.choice(["x", "y", "z", ""]) if s == "low" else R.choice(_POOL)

    n = R.choice([0, 1, 2, 5, 13, 50, 300])
    rows = [[val(c, i) for c in cols] for i in range(n)]
    enc = R.choice(["utf-8", "utf-8-sig", "cp1252", "utf-16"])
    per = max(1, -(-n // R.choice([1, 2, 3])))
    for k, start in enumerate(range(0, max(n, 1), per)):
        with open(tmp_path / f"part{k}.csv", "w", encoding=enc, newline="") as fh:
            w = csv.writer(fh)
            w.writerow(cols)
            w.writerows(rows[start:start + per])
    obj = {"name": "rand", "file": str(tmp_path / "part*.csv")}
    if R.random() < .5:
        types = {"date": "date", "num": "decimal", "unique": "varchar", "low": "select",
                 "pool": R.choice(["varchar", "picklist (multi-select)", "text"])}
        obj["fields"] = [{"name": c, "type": types[style[c]]} for c in cols if R.random() < .7]
        if obj["fields"] and R.random() < .5:
            obj["fields"][0]["picklist"] = ["x", "y", "a", "b"]
    if R.random() < .3:
        obj["mask_values"] = [R.choice(cols)]
    if R.random() < .2:
        obj["include_only"], obj["on_excluded_columns"] = R.sample(cols, R.randint(1, len(cols))), "skip"
    sys_cfg = {"null_values": R.choice([[""], ["", "NULL"], ["NULL"]])}
    bucket = R.choice(["month", "year"])

    def run(**st):
        cfg = deepcopy(_config.load(CFG))
        cfg["settings"].update(st, last_modified_bucket=bucket)
        return runner.profile_object(cfg, "x", sys_cfg, obj, NOW)

    mem = run(chunked="never")
    chk = run(chunked="always", chunk_rows=R.choice([1, 2, 3, 7, 64, 10**6]),
              memory_budget_mb=R.choice([1e-6, 0.002, 0.05, 1000]))
    assert mem.status == "Profiled", mem.reason
    _same(mem, chk)


def test_out_of_range_date_does_not_fail_the_table(tmp_path):
    (tmp_path / "d.csv").write_text("Id,ShipDate,LastModifiedDate\n1,2024-01-02,-2\n2,-2,2024-05-06\n",
                                    encoding="utf-8")
    obj = {"name": "d", "file": str(tmp_path / "d.csv"), "fields": [{"name": "ShipDate", "type": "date"}]}
    for mode in ("never", "always"):
        cfg = deepcopy(_config.load(CFG))
        cfg["settings"]["chunked"] = mode
        r = runner.profile_object(cfg, "x", {}, obj, NOW)
        assert r.status == "Profiled", r.reason
        f = {x["Field"]: x for x in r.fields}
        assert "1 unparseable dates" in f["ShipDate"]["Flags"] and f["ShipDate"]["Date min"] == "2024-01-02"
        assert r.last_modified[-1] == {"Period": "(unparseable)", "Records": 1,
                                       "% of records": None, "Cumulative %": None}


def test_chunked_never_requests_excluded_columns(monkeypatch):
    requested = []
    real = pd.read_csv

    def spy(*a, **k):
        requested.extend(str(c).lower() for c in (k.get("usecols") or []))
        return real(*a, **k)

    monkeypatch.setattr(pd, "read_csv", spy)
    r = _profile("Contact", "salesforce", chunked="always", chunk_rows=50, memory_budget_mb=0.001)
    assert r.status == "Profiled" and r.profile_mode == "chunked"
    assert requested and not {"ssn__c", "birthdate"} & set(requested)


def test_cli_chunked_run_no_leaks_and_combine(monkeypatch):
    import yaml
    monkeypatch.setenv("PROFILING_REGION", "US")
    cfg = yaml.safe_load((ROOT / "tests" / "sample_config.yaml").read_text(encoding="utf-8"))
    cfg["settings"] = {"chunked": "always", "chunk_rows": 13, "memory_budget_mb": 0.003}
    cfg["workspace"]["output_dir"] = "tests/output/chunked_cli"
    path = ROOT / "tests" / "chunked_cli_config.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    shutil.rmtree(ROOT / "tests" / "output" / "chunked_cli", ignore_errors=True)
    try:
        assert main(["profile", "-c", str(path), "-s", "salesforce", "-s", "opus"]) == 1   # bad exports fail
        assert main(["combine", "-c", str(path), "-s", "opus"]) == 0
    finally:
        path.unlink(missing_ok=True)
    out = ROOT / "tests" / "output" / "chunked_cli"
    secret = set(pd.read_csv(ROOT / "tests/samples/salesforce/Contact_part1.csv", dtype=str)["SSN__c"])
    secret |= set(pd.read_csv(ROOT / "tests/samples/opus/invoice_taxes.csv", dtype=str)["OldTaxIdNo"])
    for f in out.rglob("*.*"):
        text = f.read_text(encoding="utf-8") if f.suffix == ".json" else "\n".join(
            str(c.value) for ws in load_workbook(f) for row in ws.iter_rows() for c in row if c.value is not None)
        assert not any(v in text for v in secret), f"sensitive value leaked into {f.name}"
    wb = load_workbook(sorted((out / "opus").glob("*_combined_*.xlsx"))[-1])
    notes = wb["order_items"]["B9"].value
    assert "Profiled in chunked mode: 10 column group(s), 13-row chunks." in notes
    assert notes.count("on their own held more distinct values") == 1               # one note, not one per column
