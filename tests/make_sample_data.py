"""Generates synthetic exports + metadata for testing the profiler.
All data is fake. Usage: python tests/make_sample_data.py <out_dir>"""
from __future__ import annotations

import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

R = random.Random(42)


def _dt(start_year=2015, end=datetime(2026, 11, 30)):
    s = datetime(start_year, 1, 1)
    return s + timedelta(seconds=R.randint(0, int((end - s).total_seconds())))


def _phone():
    n = [R.randint(0, 9) for _ in range(10)]
    fmt = R.choice(["({}{}{}) {}{}{}-{}{}{}{}", "{}{}{}-{}{}{}-{}{}{}{}", "+1 {}{}{} {}{}{} {}{}{}{}", "{}{}{}{}{}{}{}{}{}{}"])
    return fmt.format(*n)


def _luhn_card():
    digits = [4] + [R.randint(0, 9) for _ in range(14)]
    s = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 0:
            d *= 2
            d = d - 9 if d > 9 else d
        s += d
    return "".join(map(str, digits)) + str((10 - s % 10) % 10)


def main(out: Path):
    sf, ns, op, meta = out / "salesforce", out / "netsuite", out / "opus", out / "metadata"
    for d in (sf, ns, op, meta):
        d.mkdir(parents=True, exist_ok=True)

    # ---------------- Salesforce Account (Data Loader style: UPPERCASE headers)
    n = 1200
    rows = []
    for i in range(n):
        created = _dt()
        mod = created + timedelta(days=R.randint(0, 900))
        rows.append({
            "ID": f"001Hs00000{i:08d}"[:18],
            "NAME": f"Company {i:04d}" + (" " if i % 97 == 0 else ""),
            "TYPE": R.choices(["Customer - Direct", "Customer - Channel", "Prospect", "Partner", "Other", ""],
                              [40, 20, 20, 5, 3, 12])[0],
            "INDUSTRY": R.choices(["Banking", "Insurance", "Healthcare", "Retail", "Legacy-Finance", ""],
                                  [25, 25, 15, 15, 2, 18])[0],
            "PHONE": _phone() if R.random() > 0.1 else "",
            "ANNUALREVENUE": str(R.choice([R.randint(10_000, 50_000_000), ""])),
            "DESCRIPTION": ("Long free text " * R.randint(1, 30)).strip() if R.random() > 0.5 else "",
            "TAX_ID__C": f"{R.randint(10,99)}-{R.randint(1000000,9999999)}",   # excluded field
            "CREATEDDATE": created.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "LASTMODIFIEDDATE": mod.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "LEGACY_CODE__C": "",
        })
    pd.DataFrame(rows).to_csv(sf / "Account_extract.csv", index=False)
    # Account without the sensitive column (what the generated query would produce)
    pd.DataFrame(rows).drop(columns=["TAX_ID__C"]).to_csv(sf / "Account_clean.csv", index=False)

    pd.DataFrame([
        {"Field Name": "Id", "Field Label": "Account ID", "Data Type": "id"},
        {"Field Name": "Name", "Field Label": "Account Name", "Data Type": "string"},
        {"Field Name": "Type", "Field Label": "Account Type", "Data Type": "picklist",
         "Picklist Values": "Customer - Direct;Customer - Channel;Prospect;Partner;Other (inactive);Reseller"},
        {"Field Name": "Industry", "Field Label": "Industry", "Data Type": "picklist",
         "Picklist Values": "Banking;Insurance;Healthcare;Retail;Manufacturing"},
        {"Field Name": "Phone", "Field Label": "Phone", "Data Type": "phone"},
        {"Field Name": "AnnualRevenue", "Field Label": "Annual Revenue", "Data Type": "currency"},
        {"Field Name": "Description", "Field Label": "Description", "Data Type": "textarea"},
        {"Field Name": "Tax_ID__c", "Field Label": "Tax ID", "Data Type": "string",
         "Security Classification": "Restricted"},
        {"Field Name": "CreatedDate", "Field Label": "Created Date", "Data Type": "datetime"},
        {"Field Name": "LastModifiedDate", "Field Label": "Last Modified Date", "Data Type": "datetime"},
        {"Field Name": "Legacy_Code__c", "Field Label": "Legacy Code", "Data Type": "string"},
    ]).to_csv(meta / "salesforce_Account_fields.csv", index=False)

    # ---------------- Salesforce Contact split into two Data Loader files, includes SSN column
    rows = []
    for i in range(800):
        rows.append({
            "Id": f"003Hs00000{i:08d}"[:18], "AccountId": f"001Hs00000{R.randint(0, 1199):08d}"[:18],
            "LastName": f"Last{i}", "Email": f"user{i}@example.com" if R.random() > 0.2 else "",
            "Birthdate": _dt(1950).strftime("%Y-%m-%d"),
            "SSN__c": f"{R.randint(100,899)}-{R.randint(10,99)}-{R.randint(1000,9999)}",
            "LeadSource": R.choice(["Web", "Referral", "Event", "Partner", ""]),
            "LastModifiedDate": _dt(2022).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        })
    df = pd.DataFrame(rows)
    df.iloc[:400].to_csv(sf / "Contact_part1.csv", index=False)
    df.iloc[400:].to_csv(sf / "Contact_part2.csv", index=False)

    # Inspector-style exports of the generated metadata queries (FieldDefinition / PicklistValueInfo)
    pd.DataFrame([
        {"QualifiedApiName": "Id", "Label": "Contact ID", "DataType": "Lookup()", "SecurityClassification": ""},
        {"QualifiedApiName": "AccountId", "Label": "Account ID", "DataType": "Lookup(Account)", "SecurityClassification": ""},
        {"QualifiedApiName": "LastName", "Label": "Last Name", "DataType": "Text(80)", "SecurityClassification": ""},
        {"QualifiedApiName": "Email", "Label": "Email", "DataType": "Email", "SecurityClassification": "Confidential"},
        {"QualifiedApiName": "Birthdate", "Label": "Birthdate", "DataType": "Date", "SecurityClassification": "Restricted"},
        {"QualifiedApiName": "SSN__c", "Label": "SSN", "DataType": "Text(11)", "SecurityClassification": "Restricted"},
        {"QualifiedApiName": "LeadSource", "Label": "Lead Source", "DataType": "Picklist", "SecurityClassification": ""},
        {"QualifiedApiName": "LastModifiedDate", "Label": "Last Modified Date", "DataType": "Date/Time", "SecurityClassification": ""},
    ]).to_csv(meta / "salesforce_Contact_fields.csv", index=False)
    pd.DataFrame([
        {"EntityParticle.QualifiedApiName": "LeadSource", "Value": v, "IsActive": a}
        for v, a in [("Web", "true"), ("Referral", "true"), ("Event", "true"), ("Phone Inquiry", "true"),
                     ("Partner", "false")]
    ]).to_csv(meta / "salesforce_Contact_picklists.csv", index=False)

    # Excel-on-Windows style CSV: cp1252 encoding with accented characters
    pd.DataFrame([{"Id": f"a0X{i:015d}", "Name": R.choice(["Café Norte", "Señor Ltd", "Müller GmbH", "Plain Co"])}
                  for i in range(50)]).to_csv(sf / "Region__c.csv", index=False, encoding="cp1252")

    # ---------------- NetSuite customer (SuiteQL export, lowercase columns, T/F booleans)
    rows = []
    for i in range(1500):
        rows.append({
            "id": str(1000 + i), "entityid": f"CUST{i:05d}" if i % 50 else f"cust-{i}",
            "companyname": f"Company {i:04d}", "category": R.choice(["1", "2", "3", "5", ""]),
            "isinactive": R.choices(["F", "T"], [90, 10])[0],
            "balance": f"{R.uniform(-500, 90000):.2f}",
            "datecreated": _dt().strftime("%m/%d/%Y"),
            "lastmodifieddate": (_dt(2020) if i != 7 else datetime(2031, 1, 1)).strftime("%m/%d/%Y %I:%M %p"),
        })
    pd.DataFrame(rows).to_csv(ns / "customer.csv", index=False)

    # ---------------- OPUS policy table (SQL client export to Excel, NULL tokens)
    rows = []
    for i in range(600):
        rows.append({
            "policy_id": str(i + 1), "policy_no": f"POL-{R.randint(100000, 999999)}",
            "status_cd": R.choice(["A", "L", "C", "P", "NULL"]),
            "effective_dt": _dt(2010).strftime("%Y-%m-%d"),
            "premium_amt": "NULL" if R.random() < 0.05 else f"{R.uniform(100, 5000):.2f}",
            "payment_ref": _luhn_card(),          # looks like card numbers -> detector should mask
            "updated_at": _dt(2023).strftime("%Y-%m-%d %H:%M:%S"),
        })
    pd.DataFrame(rows).to_excel(op / "policy.xlsx", index=False)

    # SSMS-style: INFORMATION_SCHEMA.COLUMNS export + a UTF-16 CSV export with NULL tokens
    pd.DataFrame([
        ("claim_id", "int", ""), ("claim_no", "varchar", "20"), ("status_cd", "char", "1"),
        ("loss_dt", "datetime", ""), ("claim_amt", "decimal", ""), ("adjuster_notes", "nvarchar", "-1"),
        ("row_ver", "timestamp", ""), ("scan_img", "varbinary", "-1"), ("modified_on", "datetime2", ""),
    ], columns=["COLUMN_NAME", "DATA_TYPE", "CHARACTER_MAXIMUM_LENGTH"]).to_csv(
        meta / "opus_claim.columns.csv", index=False)
    rows = []
    for i in range(300):
        rows.append({
            "claim_id": str(i + 1), "claim_no": f"CLM{i:06d}", "status_cd": R.choice(["O", "C", "R", "NULL"]),
            "loss_dt": _dt(2018).strftime("%Y-%m-%d %H:%M:%S.000"),
            "claim_amt": "NULL" if i % 9 == 0 else f"{R.uniform(50, 25000):.2f}",
            "adjuster_notes": "NULL" if i % 3 else "Called insured, awaiting documents " * R.randint(1, 5),
            "modified_on": _dt(2024).strftime("%Y-%m-%d %H:%M:%S.0000000"),
        })
    pd.DataFrame(rows).to_csv(op / "claim.csv", index=False, encoding="utf-16")

    # OPUS invoice taxes: InvoiceTaxId is a row ID that a tax_?id name pattern flags by mistake
    # (allow_fields false alarm). OldTaxIdNo also matches and holds SSN-shaped fake values, so the
    # value detector must still mask it when it is allowed.
    pd.DataFrame([
        ("InvoiceTaxId", "int", ""), ("InvoiceId", "int", ""), ("TaxCode", "varchar", "10"),
        ("TaxAmt", "decimal", ""), ("OldTaxIdNo", "varchar", "11"),
    ], columns=["COLUMN_NAME", "DATA_TYPE", "CHARACTER_MAXIMUM_LENGTH"]).to_csv(
        meta / "opus_invoice_taxes.columns.csv", index=False)
    pd.DataFrame([{
        "InvoiceTaxId": str(i + 1), "InvoiceId": str(5000 + i // 3), "TaxCode": R.choice(["VAT", "GST", "NONE"]),
        "TaxAmt": f"{R.uniform(1, 500):.2f}",
        "OldTaxIdNo": f"{R.randint(100,899)}-{R.randint(10,99)}-{R.randint(1000,9999)}",
    } for i in range(150)]).to_csv(op / "invoice_taxes.csv", index=False)

    # OPUS order items, split over two files: the chunked-vs-in-memory equivalence test table.
    # High-cardinality ID, code list, multi-select picklist, long text, NULL tokens, whitespace-only
    # and padded values, bad numbers/dates, a column with no metadata (type inferred), last-modified.
    pd.DataFrame([
        {"COLUMN_NAME": "OrderItemId", "DATA_TYPE": "uniqueidentifier"},
        {"COLUMN_NAME": "OrderId", "DATA_TYPE": "int"},
        {"COLUMN_NAME": "StatusCode", "DATA_TYPE": "select", "Picklist Values": "OPEN;SHIPPED;CANCELLED;HELD"},
        {"COLUMN_NAME": "Tags", "DATA_TYPE": "picklist (multi-select)", "Picklist Values": "red;green;blue;gold"},
        {"COLUMN_NAME": "Qty", "DATA_TYPE": "decimal"},
        {"COLUMN_NAME": "ShipDate", "DATA_TYPE": "date"},
        {"COLUMN_NAME": "Notes", "DATA_TYPE": "nvarchar", "CHARACTER_MAXIMUM_LENGTH": "-1"},
        {"COLUMN_NAME": "SkuCode", "DATA_TYPE": "varchar", "CHARACTER_MAXIMUM_LENGTH": "20"},
        {"COLUMN_NAME": "ModifiedAt", "DATA_TYPE": "datetime2"},
    ]).to_csv(meta / "opus_order_items.columns.csv", index=False)
    rows = []
    for i in range(1400):
        rows.append({
            "OrderItemId": f"{R.getrandbits(64):016x}-{i:05d}",
            "OrderId": str(9000 + i // 4),
            "StatusCode": R.choices(["OPEN", "SHIPPED", "CANCELLED", "LEGACY", "NULL", "  "], [30, 40, 10, 3, 10, 7])[0],
            "Tags": R.choice(["red", "red;blue", "green; gold", "blue;red", "purple", "", "NULL"]),
            "Qty": R.choice([str(R.randint(1, 40)), f"{R.uniform(0, 9):.2f}", "1,200", "n/a", "NULL"]),
            "ShipDate": R.choice([_dt(2019).strftime("%Y-%m-%d"), "2099-01-01", "1890-05-05", "not a date", "NULL"]),
            "Notes": "NULL" if i % 4 else "Customer asked for split delivery " * R.randint(1, 12),
            "SkuCode": R.choice(["AB-1001", "AB-1002", " CD-77", "EF_9", "ab-1001"]),
            "Channel": R.choice(["web", "store", "phone"]),        # not in metadata: type inferred
            "ModifiedAt": R.choice([_dt(2021).strftime("%Y-%m-%d %H:%M:%S.0000000"), "NULL", "garbage"]),
        })
    df = pd.DataFrame(rows)
    df.iloc[:700].to_csv(op / "order_items_part1.csv", index=False)
    df.iloc[700:].to_csv(op / "order_items_part2.csv", index=False)
    print(f"Sample data written to {out}")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "samples"))
