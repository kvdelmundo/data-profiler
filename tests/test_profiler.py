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
