"""
================================================================================
 REPAIR MASTER  --  one-time fix for rows that got mixed between counsellors
================================================================================
The local state DB (pipeline_state.db) keeps a clean copy of every analysed
call (row_meta_json). This script compares Master_Call_Intelligence with that
copy and with ERP, and fixes what does not match. NO AI calls, no re-analysis.

What it finds:
  MIXED      the row's recording belongs to a different counsellor / file
             than the row says -> rewrite the row from the clean copy
  BAD_LABEL  conversion tag / student name / joining date do not match ERP
             (e.g. a conversion written onto another counsellor's call)
             -> rewrite F:H from ERP
  DUPLICATE  the same recording appears on more than one row
             -> later copies get ai_status = "DUPLICATE" (every script
                ignores them; nothing is deleted, so it can be undone)
  MISSING    an analysed call that is not in Master at all -> listed only.
             These may have been deleted on purpose, so they are added
             back only with --add-missing.

USAGE:
    python repair_master.py            # dry run: writes master_repair_report.csv
    python repair_master.py --apply    # applies the fixes (run when no other
                                       # script is running)
    python repair_master.py --apply --add-missing   # also re-adds MISSING calls
================================================================================
"""

import os
import sys
import csv
import json
import sqlite3
from datetime import datetime

import gspread
from google.oauth2 import service_account

import project_config as _cfg
from counsellor_names import canonical_name
from erp_resync import build_erp_ledger, clean_phone
from pipeline_idempotence import recording_identity_keys, sheet_row_values
from sheet_safety import append_rows_safe

MASTER_TAB = "Master_Call_Intelligence"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DB_PATH = os.path.join(SCRIPT_DIR, "pipeline_state.db")
REPORT_PATH = os.path.join(SCRIPT_DIR, "master_repair_report.csv")
CONVERTED_TAG = "Converted (Yes)"
NOT_CONVERTED_TAG = "Not Converted"
WIDTH = 20
LAST_COL = "T"
SCOPES = ["https://www.googleapis.com/auth/spreadsheets",
          "https://www.googleapis.com/auth/drive"]
# column positions (0-based) in MASTER_HEADERS
C_NAME, C_FILE, C_LINK, C_PHONE, C_STUDENT, C_TAG, C_JOIN, C_STATUS = 0, 1, 2, 4, 5, 6, 7, 18


def load_clean_rows():
    """{identity_key: (file_id, clean_row)} from the state DB."""
    conn = sqlite3.connect(f"file:{STATE_DB_PATH}?mode=ro", uri=True)
    rows = conn.execute("""SELECT file_id, rec_link, counsellor_name, row_meta_json
                           FROM file_status WHERE status = 'COMPLETED'
                           AND row_meta_json IS NOT NULL""").fetchall()
    conn.close()
    by_key, by_file = {}, {}
    for file_id, rec_link, counsellor, meta in rows:
        try:
            r = json.loads(meta)
        except (TypeError, ValueError):
            continue
        if not isinstance(r, list) or len(r) < WIDTH - 1:
            continue
        r = (r + [""] * WIDTH)[:WIDTH]
        r[C_NAME] = canonical_name(counsellor or r[C_NAME])
        by_file[file_id] = r
        for k in recording_identity_keys(file_id, r[C_LINK] or rec_link):
            by_key[k] = file_id
    return by_key, by_file


def expected_label(clean, ledger):
    phone = clean_phone(clean[C_PHONE])
    if phone and phone in ledger:
        return [ledger[phone]["name"], CONVERTED_TAG, ledger[phone]["joining_date"]]
    return [clean[C_STUDENT], clean[C_TAG], clean[C_JOIN]]


def main():
    apply = "--apply" in sys.argv
    add_missing = "--add-missing" in sys.argv
    creds = service_account.Credentials.from_service_account_file(_cfg.CREDENTIALS_JSON_PATH, scopes=SCOPES)
    gc = gspread.authorize(creds)
    ledger = build_erp_ledger(gc)
    ws = gc.open_by_key(_cfg.SOURCE_SPREADSHEET_ID).worksheet(MASTER_TAB)
    values = ws.get_all_values()
    by_key, by_file = load_clean_rows()

    report, updates = [], []
    seen_files = {}
    for row_num, row in enumerate(values[1:], start=2):
        row = (row + [""] * WIDTH)[:WIDTH]
        status = str(row[C_STATUS]).strip().upper()
        file_id = None
        for k in recording_identity_keys(recording_link=row[C_LINK]):
            file_id = by_key.get(k) or file_id
        if status == "DUPLICATE":
            continue
        if not file_id:
            if status in {"COMPLETED", "DONE"}:
                report.append([row_num, "NOT_IN_LOCAL_DB", row[C_NAME], row[C_FILE], "", "left as is"])
            continue
        clean = by_file[file_id]

        if file_id in seen_files:
            report.append([row_num, "DUPLICATE", row[C_NAME], row[C_FILE],
                           f"same recording as row {seen_files[file_id]}", "marked DUPLICATE"])
            updates.append({"range": f"S{row_num}", "values": [["DUPLICATE"]]})
            continue
        seen_files[file_id] = row_num

        label = expected_label(clean, ledger)
        if (canonical_name(row[C_NAME]) != clean[C_NAME]
                or row[C_FILE].strip() != str(clean[C_FILE]).strip()
                or status not in {"COMPLETED", "DONE"}):
            fixed = list(clean)
            fixed[C_STUDENT], fixed[C_TAG], fixed[C_JOIN] = label
            report.append([row_num, "MIXED", row[C_NAME], row[C_FILE],
                           f"recording belongs to {clean[C_NAME]} / {clean[C_FILE]}",
                           "row rewritten from local copy"])
            updates.append({"range": f"A{row_num}:{LAST_COL}{row_num}",
                            "values": [sheet_row_values(fixed)]})
        elif row[C_TAG].strip() != CONVERTED_TAG and label[1] == CONVERTED_TAG:
            report.append([row_num, "BAD_LABEL", row[C_NAME], row[C_FILE],
                           "ERP shows this student joined", "F:H rewritten from ERP"])
            updates.append({"range": f"F{row_num}:H{row_num}", "values": [label]})
        elif row[C_TAG].strip() == CONVERTED_TAG and label[1] != CONVERTED_TAG:
            # Never demote automatically (ERP may be incomplete); list it for a human.
            report.append([row_num, "CHECK_LABEL", row[C_NAME], row[C_FILE],
                           "sheet says Converted but the phone is not in ERP",
                           "not changed, please check"])

    missing = [fid for fid in by_file if fid not in seen_files]
    to_append = []
    for fid in missing:
        clean = list(by_file[fid])
        clean[C_STUDENT], clean[C_TAG], clean[C_JOIN] = expected_label(clean, ledger)
        to_append.append(sheet_row_values(clean))
        report.append(["new", "MISSING", clean[C_NAME], clean[C_FILE], "analysed but not in Master",
                       "appended" if add_missing else "listed only (use --add-missing to add)"])

    with open(REPORT_PATH, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Row", "Problem", "Counsellor On Sheet", "File On Sheet", "Detail", "Fix"])
        w.writerows(report)

    counts = {}
    for r in report:
        counts[r[1]] = counts.get(r[1], 0) + 1
    print(f"Checked {len(values) - 1} Master rows at {datetime.now():%Y-%m-%d %H:%M}.")
    for k, v in sorted(counts.items()):
        print(f"  {k}: {v}")
    print(f"Full list: {REPORT_PATH}")

    if not apply:
        print("Dry run only. Run with --apply to fix these rows.")
        return
    # Re-check that the sheet did not change while we were working.
    before = [r[2] if len(r) > 2 else "" for r in values]
    while before and not before[-1]:
        before.pop()
    if ws.col_values(3) != before:
        print("Master changed while checking (another script running?). Nothing written; run again.")
        return
    if updates:
        ws.batch_update(updates)
    if add_missing:
        append_rows_safe(ws, to_append)
    else:
        to_append = []
    print(f"Applied {len(updates)} row fixes and appended {len(to_append)} missing calls.")


if __name__ == "__main__":
    main()
