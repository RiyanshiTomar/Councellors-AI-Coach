"""
================================================================================
 ERP RE-SYNC  --  late conversions ko correct karo (model sahi label se seekhe)
================================================================================
KYUN CHAHIYE (asli bug jo yeh theek karta hai):
  intelligence_engine.py ek call ko "Not Converted" mark kar deta hai agar wo
  15 din purani ho jaaye aur tab tak ERP mein na dikhi ho. Uske baad wo row
  COMPLETED ho ke LOCK ho jaati hai -- aur dobara kabhi ERP se check nahi hoti
  (`if file_id in completed_file_ids: continue`).

  Problem: agar ERP ka dump LATE update hua (maan lo call ke 16+ din baad) aur
  wo student actually CONVERT ho gaya tha, to Master mein wo hamesha ke liye
  galat "Not Converted" pada rahega -- aur conversion_predictor.py us GALAT
  label se seekhega. Yeh model ko kharab karta hai.

KYA KARTA HAI:
  Har run pe Master_Call_Intelligence ki un rows ko dobara ERP se match karta
  hai jinka tag abhi "Converted (Yes)" NAHI hai. Jo phone ab ERP (converted
  list) mein aa gaye hain, unhe correct kar deta hai:
     conversion_tag -> "Converted (Yes)", student_name + joining_date update.
  Saath hi us call ki purani prediction ka resolution RESET kar deta hai
  (prediction_log mein actual_outcome=NULL) taaki agli predictor run use
  CORRECT label ke against dobara resolve kare -- matlab model ko sahi feedback
  mile: "isko No bola tha, par actually Converted nikla".

SAFE / ONE-DIRECTIONAL:
  - Sirf Not-Converted -> Converted correct karta hai (kyunki ERP catch-up hota
    hai). ULTA kabhi nahi (Converted ko Not-Converted nahi banata) -- ERP
    incomplete ho sakti hai, isliye kisi confirmed conversion ko demote karna
    galat hoga.
  - Analysis fields (scores/persona/story) ko HAATH NAHI lagata -- sirf label
    (tag + name + joining date) correct karta hai.
  - Baaki koi existing tab/script chhuata nahi.

USAGE:
    python erp_resync.py
================================================================================
"""

import project_config as _cfg
import os
import re
import sqlite3
import logging
from datetime import datetime

import pandas as pd
import gspread
from google.oauth2 import service_account

# ==============================================================================
# CONFIG  (intelligence_engine.py ke saath consistent)
# ==============================================================================

CREDENTIALS_JSON_PATH = _cfg.CREDENTIALS_JSON_PATH  # set in project_config.py
ERP_SPREADSHEET_URL = _cfg.ERP_SPREADSHEET_URL  # set in project_config.py
TARGET_SPREADSHEET_ID = _cfg.SOURCE_SPREADSHEET_ID  # set in project_config.py
MASTER_TAB = "Master_Call_Intelligence"
ERP_WORKSHEET = _cfg.ERP_WORKSHEET  # set in project_config.py

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DB_PATH = os.path.join(SCRIPT_DIR, "pipeline_state.db")
LOG_FILE_PATH = os.path.join(SCRIPT_DIR, "erp_resync.log")

# Master column positions (MASTER_HEADERS ke hisaab se, 1-indexed):
#   F=student_name(6)  G=conversion_tag(7)  H=joining_date(8)
# In teeno ko ek range F:H mein ek saath update karte hain.
COL_STUDENT_NAME = "F"
COL_JOINING_DATE = "H"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",  # ERP sheet open_by_url ke liye
]

CONVERTED_TAG = "Converted (Yes)"


# ==============================================================================
# LOGGING
# ==============================================================================

def setup_logging():
    logger = logging.getLogger("erp_resync")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%Y-%m-%d %H:%M:%S")

    fh = logging.FileHandler(LOG_FILE_PATH, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    logger.addHandler(ch)
    return logger

log = setup_logging()


# ==============================================================================
# ERP LEDGER  (wahi logic jo intelligence_engine.build_erp_sync_cache use karta)
# ==============================================================================

def build_erp_ledger(g_client):
    log.info("Loading converted-students ledger from ERP...")
    try:
        erp_sheet = g_client.open_by_url(ERP_SPREADSHEET_URL).worksheet(ERP_WORKSHEET)
        df_erp = pd.DataFrame(erp_sheet.get_all_records())
    except Exception as e:
        log.error(f"ERP read failed: {e}")
        return {}

    df_erp.columns = [str(c).strip().lower() for c in df_erp.columns]
    phone_col = date_col = name_col = None
    for col in df_erp.columns:
        if "primary" in col or "mobile" in col or "phone" in col:
            phone_col = col
        if "joining" in col or "join" in col:
            date_col = col
        if "parent" in col or "student" in col or "candidate" in col:
            name_col = col
    if not phone_col:
        phone_col = df_erp.columns[-1]

    ledger = {}
    for _, row in df_erp.iterrows():
        clean = re.sub(r"\D", "", str(row.get(phone_col, "")))[-10:]
        if len(clean) == 10:
            raw_name = str(row.get(name_col, "Verified Student")).strip() if name_col else "Verified Student"
            name = raw_name.split("  ")[0] if raw_name else "Verified Student"
            ledger[clean] = {
                "name": name or "Verified Student",
                "joining_date": str(row.get(date_col, "-")).strip() if date_col else "-",
            }
    log.info(f"ERP ledger: {len(ledger)} converted phone numbers.")
    return ledger


def clean_phone(raw):
    digits = re.sub(r"\D", "", str(raw))
    return digits[-10:] if len(digits) >= 10 else None


# ==============================================================================
# PREDICTION-LOG RESET  (corrected calls ko model dobara sahi se resolve kare)
# ==============================================================================

def reset_prediction_resolution(recording_links):
    """Corrected calls ki purani (galat label ke against ki gayi) resolution
    ko NULL kar deta hai, taaki agli conversion_predictor run inhe CORRECT
    ('Converted') label ke against dobara resolve kare aur was_correct sahi ho.
    Original predicted_outcome/probability chhuata NAHI -- sirf resolution."""
    if not recording_links or not os.path.exists(STATE_DB_PATH):
        return 0
    conn = sqlite3.connect(STATE_DB_PATH)
    reset = 0
    try:
        # prediction_log table kabhi na bani ho to chup-chaap skip
        exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='prediction_log'"
        ).fetchone()
        if not exists:
            return 0
        for link in recording_links:
            if not link:
                continue
            cur = conn.execute("""
                UPDATE prediction_log
                SET actual_outcome = NULL, was_correct = NULL, resolved_at = NULL
                WHERE recording_link = ? AND actual_outcome IS NOT NULL
                  AND actual_outcome != ?
            """, (link, CONVERTED_TAG))
            reset += cur.rowcount
        conn.commit()
    except Exception as e:
        log.warning(f"Prediction-log reset skipped: {e}")
    finally:
        conn.close()
    return reset


# ==============================================================================
# MAIN
# ==============================================================================

def main():
    log.info("=" * 70)
    log.info("ERP RE-SYNC STARTED (correcting late conversions)")
    log.info("=" * 70)

    creds = service_account.Credentials.from_service_account_file(CREDENTIALS_JSON_PATH, scopes=SCOPES)
    g_client = gspread.authorize(creds)

    ledger = build_erp_ledger(g_client)
    if not ledger:
        log.warning("ERP ledger empty -- nothing to re-sync. Done.")
        return

    master = g_client.open_by_key(TARGET_SPREADSHEET_ID).worksheet(MASTER_TAB)
    records = master.get_all_records()
    if not records:
        log.info("Master empty -- nothing to re-sync.")
        return

    batch_updates = []
    corrected_links = []
    corrected = 0

    for idx, r in enumerate(records):
        row_num = idx + 2  # +1 header, +1 for 1-indexing
        tag = str(r.get("conversion_tag", "")).strip()
        if tag == CONVERTED_TAG:
            continue  # already correct -- kabhi demote nahi karte

        phone = clean_phone(r.get("student_phone", ""))
        if not phone or phone not in ledger:
            continue

        # Yeh row ab ERP mein CONVERTED hai par Master mein nahi -> correct karo.
        info = ledger[phone]
        # F:H = student_name, conversion_tag, joining_date (ek saath)
        link = str(r.get("recording_link", "")).strip()
        batch_updates.append({
            "range": f"{COL_STUDENT_NAME}{row_num}:{COL_JOINING_DATE}{row_num}",
            "values": [[info["name"], CONVERTED_TAG, info["joining_date"]]],
            "_row": row_num, "_link": link, "_phone": phone,
        })

    if not batch_updates:
        log.info("No stale labels found -- Master already in sync with ERP. Done.")
        return

    # SAFETY (2026-10-06 mix-up fix): re-read the identity columns right before
    # writing and only touch rows that still hold the same recording + phone.
    # A row that moved since we read it is skipped (next run will catch it),
    # so a conversion can never land on another counsellor's call.
    live_links = master.col_values(3)   # C = recording_link
    live_phones = master.col_values(5)  # E = student_phone
    safe = []
    for u in batch_updates:
        i = u["_row"] - 1
        same_link = i < len(live_links) and str(live_links[i]).strip() == u["_link"]
        same_phone = i < len(live_phones) and clean_phone(live_phones[i]) == u["_phone"]
        if not (same_link and same_phone):
            log.warning(f"  Row {u['_row']} changed since it was read -- skipped (no write).")
            continue
        safe.append({"range": u["range"], "values": u["values"]})
        if u["_link"]:
            corrected_links.append(u["_link"])
        log.info(f"  Correcting row {u['_row']}: {u['_phone']} -> '{CONVERTED_TAG}' ({u['values'][0][0]})")
    corrected = len(safe)
    if not safe:
        log.info("Nothing safe to write this run.")
        return
    master.batch_update(safe)
    log.info(f"{corrected} Master row(s) corrected to '{CONVERTED_TAG}'.")

    reset = reset_prediction_resolution(corrected_links)
    log.info(f"{reset} past prediction(s) reset for re-resolution (model will "
             f"re-learn these with the corrected label on next predictor run).")

    log.info("=" * 70)
    log.info("ERP RE-SYNC COMPLETE")
    log.info("=" * 70)


if __name__ == "__main__":
    main()
