"""
================================================================================
 DATA HEALTH  --  how much data there is, and how far to trust the insights
================================================================================
Builds the `Data_Health` tab (Sheet 1). No AI calls, only counting, so it is
cheap and fast.

Sections:
  1. Recordings        -- received, analysed, waiting, errors
  2. Overview window   -- the calls the Counsellor_Overview is built on
  3. Can we trust it?  -- each check gets PASS / WARN / FAIL with the reason
  4. Per counsellor    -- whose numbers are solid and whose are too thin

It only reads (pipeline_state.db, Master_Call_Intelligence,
Conversion_Predictions, call_signals_cache.json) and writes only its own tab.

USAGE:
    python data_health.py
================================================================================
"""

import os
import sqlite3
import logging
from datetime import datetime, timedelta

import pandas as pd
import gspread
from google.oauth2 import service_account

import call_signals as cs
from counsellor_names import canonical_name
from counsellor_overview import (
    CREDENTIALS_JSON_PATH, SOURCE_SPREADSHEET_ID, MASTER_TAB, PREDICTIONS_TAB,
    MATURITY_DAYS, MIN_CALLS_FOR_CONFIDENCE,
    MIN_SIGNAL_CALLS_FOR_JUDGEMENT, CONVERTED_TAG,
    prepare_master, compute_windows, window_slice, rate_of, rate_of_actual,
    get_records_safe, ensure_tab, _cell,
)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DB_PATH = os.path.join(SCRIPT_DIR, "pipeline_state.db")
LOG_FILE_PATH = os.path.join(SCRIPT_DIR, "data_health.log")

HEALTH_TAB = "Data_Health"
HEALTH_HEADERS = ["Section", "Check", "Value", "What It Means"]

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

GOOD_WINDOW_CALLS = 200
WEAK_WINDOW_CALLS = 80
GOOD_SIGNAL_COVERAGE = 0.70
WEAK_SIGNAL_COVERAGE = 0.40


def setup_logging():
    logger = logging.getLogger("data_health")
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
# DATA GATHERING
# ==============================================================================

def state_db_counts():
    """pipeline_state.db se: Drive me jo bhi file mili, uska status.
    Yahi "total recordings till date" ka sabse sahi source hai -- Master me
    sirf ANALYSED wali aati hain, isliye Master ki ginti poori tasveer nahi."""
    if not os.path.exists(STATE_DB_PATH):
        return {}, 0, 0, {}
    conn = sqlite3.connect(STATE_DB_PATH)
    try:
        by_status = dict(conn.execute(
            "SELECT status, COUNT(*) FROM file_status GROUP BY status").fetchall())
        total = int(conn.execute("SELECT COUNT(*) FROM file_status").fetchone()[0])
        # No-phone files: inhe ERP se kabhi match nahi kiya ja sakta (filename me
        # 10-digit number nahi), isliye ye na train hoti hain na predict.
        no_phone = int(conn.execute(
            "SELECT COUNT(*) FROM file_status WHERE last_error LIKE '%phone%'"
        ).fetchone()[0])
        # pichhle 15 din me kitni NAYI files process hui (updated_at proxy)
        cutoff = (datetime.now() - timedelta(days=MATURITY_DAYS)).isoformat()
        recent_seen = int(conn.execute(
            "SELECT COUNT(*) FROM file_status WHERE updated_at >= ?", (cutoff,)
        ).fetchone()[0])
        in_window = int(conn.execute(
            "SELECT COUNT(*) FROM file_status WHERE status = 'SKIPPED_RECENT' "
            "AND COALESCE(last_error, '') NOT LIKE '%phone%'"
        ).fetchone()[0])
        err = dict(conn.execute(
            "SELECT COALESCE(NULLIF(TRIM(last_error), ''), '(no error text)'), COUNT(*) "
            "FROM file_status WHERE status = 'ERROR' GROUP BY 1 ORDER BY 2 DESC LIMIT 5"
        ).fetchall())
    except Exception as e:
        log.warning(f"Could not read the state DB: {e}")
        return {}, 0, 0, {}
    finally:
        conn.close()
    return by_status, total, no_phone, {"recent_seen": recent_seen, "errors": err, "in_window": in_window}


def real_world_from_log():
    """prediction_log se ASLI live performance -- yahi batata hai ki prediction
    par bharosa kitna karein (test-set accuracy se zyada sach ye hai)."""
    if not os.path.exists(STATE_DB_PATH):
        return {}
    conn = sqlite3.connect(STATE_DB_PATH)
    try:
        rows = conn.execute("""
            SELECT predicted_outcome, actual_outcome, COUNT(*)
            FROM prediction_log
            WHERE actual_outcome IS NOT NULL AND actual_outcome != ''
            GROUP BY 1, 2""").fetchall()
        unresolved = int(conn.execute(
            "SELECT COUNT(*) FROM prediction_log WHERE actual_outcome IS NULL"
        ).fetchone()[0])
    except Exception:
        return {}
    finally:
        conn.close()

    total = sum(r[2] for r in rows)
    if not total:
        return {"resolved": 0, "unresolved": unresolved}
    correct = sum(n for p, a, n in rows if p == a)
    actual_yes = sum(n for p, a, n in rows if a == CONVERTED_TAG)
    pred_yes = sum(n for p, a, n in rows if p == CONVERTED_TAG)
    caught = sum(n for p, a, n in rows if a == CONVERTED_TAG and p == CONVERTED_TAG)
    base = actual_yes / total
    prec = (caught / pred_yes) if pred_yes else 0.0
    return {
        "resolved": total, "unresolved": unresolved,
        "accuracy": round(100 * correct / total, 1),
        "baseline": round(100 * (1 - base), 1),
        "base_rate": round(100 * base, 1),
        "precision": round(100 * prec, 1),
        "recall": round(100 * caught / actual_yes, 1) if actual_yes else 0.0,
        "lift": round(prec / base, 2) if base else 0.0,
    }


def signal_coverage(df):
    """Kitni calls ke paas blind signals hain. Signals `call_description` se
    bante hain -- jis purani call me wo column hi nahi bhara tha, uske signals
    nahi ban sakte, aur wahi strength/gap ki quality girati hai."""
    cache = cs.load_cache()
    if "call_description" not in df.columns or df.empty:
        return 0, len(df)
    have = 0
    for desc in df["call_description"]:
        key, _ = cs.text_key(str(desc))
        if isinstance(cache.get(key), dict):
            have += 1
    return have, len(df)


# ==============================================================================
# BUILD ROWS
# ==============================================================================

def verdict(ok, warn):
    return "PASS" if ok else ("WARN" if warn else "FAIL")


def build_rows(mdf, pdf, by_status, total_files, no_phone, extra, rw):
    R = []

    def add(sec, metric, value, meaning=""):
        R.append([sec, metric, value, meaning])

    cur_s, cur_e, _prev_s, _prev_e = compute_windows()
    cur = window_slice(mdf, cur_s, cur_e)
    decided = mdf[mdf["_decided"] & (~mdf["_pre_enrolled"])]

    # ---------- 1. RECORDINGS ----------
    analysed = int(by_status.get("COMPLETED", 0))
    waiting = int(extra.get("in_window", 0))
    errored = int(by_status.get("ERROR", 0))
    queued = int(by_status.get("PENDING", 0))
    S = "1. Recordings"
    add(S, "Report updated", datetime.now().strftime("%Y-%m-%d %H:%M"), "Rebuilt on every run.")
    add(S, "Files found in Drive", total_files, "Everything the pipeline has seen so far.")
    add(S, "Calls analysed (in Master)", analysed, "")
    add(S, "Calls inside the 15-day window", waiting,
        "Result not known yet. These are in Conversion_Predictions.")
    add(S, "Waiting to be analysed", queued, "Picked up on the next run.")
    add(S, "Failed", errored, "Download or analysis failed. Top reasons are in section 3.")
    add(S, "Skipped: no phone number in file name", no_phone,
        "Mostly date-named Google Docs, not call recordings. A real recording needs "
        "the student's 10-digit number in its file name to be matched with ERP.")

    # ---------- 2. OVERVIEW WINDOW ----------
    c_conv, c_n, c_rate = rate_of(cur)
    sig_have, sig_tot = signal_coverage(cur)
    sig_cov = (sig_have / sig_tot) if sig_tot else 0.0
    per_counsellor = {}
    for name, g in cur.groupby("counsellor_name"):
        cc, nn, rr = rate_of(g)
        sh, _ = signal_coverage(g)
        per_counsellor[canonical_name(name)] = (nn, cc, rr, sh)
    enough = sum(1 for v in per_counsellor.values() if v[0] >= MIN_CALLS_FOR_CONFIDENCE)
    pending_rows = 0 if pdf is None or pdf.empty else len(pdf)

    S = "2. Overview window"
    add(S, "Period", f"{cur_s.date()} to {(cur_e - timedelta(days=1)).date()}",
        f"Ends {MATURITY_DAYS} days ago, so every call in it has a final result.")
    add(S, "Calls", c_n, "")
    add(S, "Admissions", c_conv, "")
    add(S, "Admissions per 100 calls", c_rate, "")
    add(S, "Counsellors with enough calls", f"{enough} of {len(per_counsellor)}",
        f"Needs {MIN_CALLS_FOR_CONFIDENCE}+ calls. Others are marked as an early read.")
    add(S, "Calls with a detailed summary", f"{sig_have} of {sig_tot}",
        "The coaching actions come from these summaries.")
    add(S, "Leads on the follow-up list", pending_rows, "Rows in Conversion_Predictions.")

    # ---------- 3. CAN WE TRUST IT? ----------
    checks = [
        ("Enough calls in the window", f"{c_n} calls",
         verdict(c_n >= GOOD_WINDOW_CALLS, c_n >= WEAK_WINDOW_CALLS),
         f"{GOOD_WINDOW_CALLS}+ is solid. Under {WEAK_WINDOW_CALLS}, patterns are not reliable."),
        ("Calls have a detailed summary", f"{100*sig_cov:.0f} of every 100",
         verdict(sig_cov >= GOOD_SIGNAL_COVERAGE, sig_cov >= WEAK_SIGNAL_COVERAGE),
         "Older calls have no summary, so they give no coaching actions. New calls always do."),
    ]
    thin = [n for n, v in per_counsellor.items() if v[0] < MIN_CALLS_FOR_CONFIDENCE]
    checks.append((
        "Every counsellor has enough calls", f"{len(thin)} with too few",
        verdict(not thin, len(thin) <= len(per_counsellor) // 3),
        ("Their actions are left out on purpose: " + ", ".join(sorted(thin)[:8])
         + ("..." if len(thin) > 8 else "")) if thin else "All good."))
    if rw.get("resolved"):
        good = rw["accuracy"] > rw["baseline"] and rw["lift"] >= 1.2
        checks.append((
            "Predictions were right on real results",
            f"{rw['accuracy']} correct per 100 (saying No to all: {rw['baseline']})",
            verdict(good, rw["lift"] >= 1.0),
            f"Based on {rw['resolved']} calls with a known result. Until this passes, "
            f"counsellors only see Follow-Up Priority, not a Yes/No."))
    else:
        checks.append(("Predictions were right on real results", "No results yet", "WARN",
                       f"Results arrive {MATURITY_DAYS} days after each call."))
    n_pre = int(mdf["_pre_enrolled"].sum())
    checks.append((
        "Already-joined students removed", f"{n_pre} calls",
        "PASS",
        "Calls to students who had already joined are not counted as admissions."))
    if errored:
        top_err = list(extra.get("errors", {}).items())[:3]
        checks.append((
            "Failed recordings", errored, "WARN",
            "Top reasons: " + " | ".join(f"{str(k)[:70]} ({v})" for k, v in top_err)
            if top_err else "Download or analysis failed."))

    fails = sum(1 for c in checks if c[2] == "FAIL")
    warns = sum(1 for c in checks if c[2] == "WARN")
    overall = "WEAK" if fails else ("OK" if warns else "STRONG")
    S = "3. Can we trust it?"
    add(S, "Overall", overall,
        f"{fails} FAIL and {warns} WARN below." if fails or warns else "Data is solid.")
    for metric, value, v, meaning in checks:
        add(S, f"[{v}] {metric}", value, meaning)

    # ---------- 4. PER COUNSELLOR ----------
    S = "4. Per counsellor"
    add(S, "Counsellor", "Calls | Admissions | per 100 | with summary", "")
    for name, (nn, cc, rr, sh) in sorted(per_counsellor.items(), key=lambda kv: -kv[1][0]):
        if nn < MIN_CALLS_FOR_CONFIDENCE:
            note = f"Too few calls ({nn}). Treat as an early read."
        elif sh < MIN_SIGNAL_CALLS_FOR_JUDGEMENT:
            note = f"Only {sh} detailed summaries, so actions may be missing."
        else:
            note = "Solid."
        add(S, name, f"{nn} | {cc} | {rr} | {sh}", note)
    l_conv, l_n, l_rate = rate_of_actual(decided)
    add(S, "All counsellors, all time", f"{l_n} | {l_conv} | {l_rate} |",
        "Matches the conversion_tag column in Master.")

    return R, overall, c_n, sig_cov


# ==============================================================================
# MAIN
# ==============================================================================

def main():
    log.info("=" * 70)
    log.info("DATA HEALTH BUILD STARTED")
    log.info("=" * 70)

    creds = service_account.Credentials.from_service_account_file(
        CREDENTIALS_JSON_PATH, scopes=SCOPES)
    ss = gspread.authorize(creds).open_by_key(SOURCE_SPREADSHEET_ID)

    master_records = get_records_safe(ss, MASTER_TAB)
    if not master_records:
        log.warning("Master is empty. Data_Health not built.")
        return
    mdf = pd.DataFrame(master_records)
    mdf = mdf[mdf.get("ai_status", "").astype(str).str.upper() == "COMPLETED"].copy()
    mdf = prepare_master(mdf)

    pred_records = get_records_safe(ss, PREDICTIONS_TAB)
    pdf = pd.DataFrame(pred_records) if pred_records else pd.DataFrame()

    by_status, total_files, no_phone, extra = state_db_counts()
    rw = real_world_from_log()
    rows, overall, window_calls, sig_cov = build_rows(
        mdf, pdf, by_status, total_files, no_phone, extra, rw)

    ws = ensure_tab(ss, HEALTH_TAB, HEALTH_HEADERS, rows=1000, cols=6)
    ws.clear()
    ws.update(range_name="A1", values=[HEALTH_HEADERS] + [[_cell(v) for v in r] for r in rows])

    log.info(f"Data_Health built: {len(rows)} rows | {overall} | window calls {window_calls} | "
             f"summary coverage {100*sig_cov:.0f}% | files {total_files}")
    log.info("=" * 70)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("DATA HEALTH BUILD FAILED (unhandled error)")
        raise
