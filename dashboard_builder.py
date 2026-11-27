"""
================================================================================
 COUNSELLOR DASHBOARD BUILDER  (v2 -- per-week cohort metrics, self-contained
 Main_Dashboard, auto Focus_5 tab)
================================================================================
Yeh script intelligence_engine.py se BILKUL ALAG hai aur usse touch nahi
karta. Yeh sirf PADHTA hai:
    - Master_Call_Intelligence tab (jo intelligence_engine.py bharta hai)
aur LIKHTA hai dashboard spreadsheet mein:
    - Main_Dashboard          -> per-counsellor, PER-WEEK cohort snapshot
                                 (self-contained: reason + explanation +
                                  actionable action + training script)
    - Focus_5_Counsellors     -> sirf 5 focus counsellors, week-over-week
                                 conversion comparison (auto-generated,
                                 manual XLOOKUP ki zaroorat nahi)
    - Detailed_Drop_Analysis  -> per-counsellor top-3 drop reasons (weekly)
                                 ab action + script bhi

--------------------------------------------------------------------------------
V2 KEY CHANGE (kyun): pehle total_analyzed_calls / dropped_calls LIFETIME
cumulative the (poori history har week re-stamp hoti thi), isliye
change_vs_last_week hamesha "badh gaya" dikhata tha aur conversion IMPROVEMENT
kabhi measure nahi hota tha. Ab har row ek (counsellor x calendar-week) COHORT
hai -- us week mein hui calls ka conversion RATE -- taaki 5 focus counsellors
ka hafta-dar-hafta sudhaar sach mein dikhe.

NOTE: Master mein sirf woh calls aati hain jinka outcome pata hai (Converted /
Not Converted). 15-din-buffer wali PENDING calls yahan nahi hoti (woh
conversion_predictor.py handle karta hai). Isliye bilkul recent week ka rate
provisional hota hai jab tak buffer clear na ho.

REASON CATEGORIZATION + CACHE: the_drop_off_leakage free-text hai, isliye
Gemini se 4-6 clean categories mein group karwate hain, aur SAATH mein har
category ke liye ek actionable_action aur ek training_script bhi. Kyunki daily
run pe har (counsellor x week) ke liye Gemini call mehenga/slow hai, result ko
reason_cache.json mein cache karte hain -- agar us cohort ke leakage reasons
badle nahi to Gemini dobara call nahi hota.

USAGE:
    python dashboard_builder.py

Same JSON credentials file chahiye jo intelligence_engine.py use karti hai.
================================================================================
"""

import os
import re
import json
import time
import hashlib
import logging
from datetime import datetime, timedelta

import pandas as pd
import gspread

from google.oauth2 import service_account
from googleapiclient.discovery import build
from google import genai
from google.genai import types

# ==============================================================================
# CONFIGURATION
# ==============================================================================

CREDENTIALS_JSON_PATH = "top-geography-499806-m4-e44d5500cec4.json"

# Source: jahan se data PADHNA hai (intelligence_engine.py isi mein likhta hai)
SOURCE_SPREADSHEET_ID = "1VjL_JyjdxkN0m-ZMOybP_GhcAoZODqJOGY5RVQtIKEg"
SOURCE_TAB_NAME = "Master_Call_Intelligence"

# Destination dashboard spreadsheet.
DASHBOARD_SPREADSHEET_ID = "1z9r_E_smeGNSDLOcZhTuwDPCsrdAsJRKWWPGFCm2t40"

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
MAIN_DASHBOARD_TAB = "Main_Dashboard"
FOCUS_TAB = "Focus_5_Counsellors"
DETAILED_TAB = "Detailed_Drop_Analysis"

# 5 focus counsellors ke naam ab focus_config.py mein hain (ek hi jagah,
# dono scripts wahi use karte hain).
from focus_config import FOCUS_COUNSELLORS

# Kitne haftey peeche tak ke cohorts build karne hain (cost/latency bound).
# Purane weeks change nahi hote, aur improvement-tracking recent-focused hai.
MAX_WEEKS_BACK = 26

REASON_CACHE_PATH = os.path.join(SCRIPT_DIR, "reason_cache.json")
LOG_FILE_PATH = os.path.join(SCRIPT_DIR, "dashboard_builder.log")

GEMINI_MODEL = "gemini-2.5-flash"
GEMINI_LOCATION = "us-central1"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/cloud-platform",
]
# ==============================================================================
# LOGGING
# ==============================================================================

def setup_logging():
    logger = logging.getLogger("dashboard_builder")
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
# SERVICE INIT
# ==============================================================================

def init_services():
    creds = service_account.Credentials.from_service_account_file(CREDENTIALS_JSON_PATH, scopes=SCOPES)
    g_client = gspread.authorize(creds)
    drive_service = build("drive", "v3", credentials=creds)
    ai_client = genai.Client(
        vertexai=True,
        project=creds.project_id,
        location=GEMINI_LOCATION,
        credentials=creds,
    )
    log.info("Services initialized (Sheets, Drive, Vertex AI).")
    return g_client, drive_service, ai_client


def get_dashboard_spreadsheet(g_client):
    try:
        ss = g_client.open_by_key(DASHBOARD_SPREADSHEET_ID)
        log.info(f"Opened dashboard spreadsheet: {ss.url}")
        return ss
    except Exception as e:
        raise RuntimeError(
            f"Could not open dashboard spreadsheet (ID: {DASHBOARD_SPREADSHEET_ID}). "
            f"Check that the service account email has Editor access on this sheet "
            f"(Share button in Google Sheets). Original error: {e}"
        )


def ensure_tab_exists(spreadsheet, tab_name, headers, rows=4000, cols=30):
    try:
        ws = spreadsheet.worksheet(tab_name)
        existing_header = ws.row_values(1)
        if existing_header != headers:
            if not existing_header:
                ws.append_row(headers)
            else:
                # Header badla hai (v1 -> v2 upgrade). v1 mein numbers LIFETIME
                # cumulative the, v2 mein per-week cohort -- dono comparable
                # NAHI hain, aur column layout bhi alag hai. Isliye purana data
                # ek baar clear karke naya header likh dete hain (warna old rows
                # galat columns mein align ho jaayenge). Focus_5 waise bhi har
                # run rebuild hota hai.
                log.warning(f"'{tab_name}' ka header badla (schema upgrade). "
                            f"Purana (incompatible) data clear kiya ja raha hai.")
                ws.clear()
                ws.append_row(headers)
        return ws
    except gspread.exceptions.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=tab_name, rows=rows, cols=cols)
        ws.append_row(headers)
        return ws


def _col_letter(n):
    """1-indexed column number -> A1 letter (handles >26 columns)."""
    result = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result = chr(ord("A") + rem) + result
    return result


def format_header_row(spreadsheet, worksheet, num_cols, header_color):
    try:
        sheet_id = worksheet.id
        body = {
            "requests": [
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": 0,
                            "endRowIndex": 1,
                            "startColumnIndex": 0,
                            "endColumnIndex": num_cols,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": header_color,
                                "textFormat": {
                                    "bold": True,
                                    "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                                },
                                "horizontalAlignment": "CENTER",
                            }
                        },
                        "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment)",
                    }
                },
                {
                    "updateSheetProperties": {
                        "properties": {
                            "sheetId": sheet_id,
                            "gridProperties": {"frozenRowCount": 1},
                        },
                        "fields": "gridProperties.frozenRowCount",
                    }
                },
            ]
        }
        spreadsheet.batch_update(body)
    except Exception as e:
        log.warning(f"Could not format header for '{worksheet.title}': {e}")


def color_change_column(spreadsheet, worksheet, row_numbers_and_texts, change_col_index):
    """change_vs_last_week column ko row-by-row conditional color deta hai.
    Ab yeh CONVERSION-oriented hai: conversion improve hua -> green, gira ->
    red, baseline/same -> grey. (Pehle drop-oriented tha; ab logic ulti hai
    kyunki conversion badhna ACCHHA hai.)"""
    GREEN = {"red": 0.85, "green": 0.94, "blue": 0.83}
    RED = {"red": 0.96, "green": 0.80, "blue": 0.80}
    GREY = {"red": 0.93, "green": 0.93, "blue": 0.93}

    requests = []
    for row_num, text in row_numbers_and_texts:
        text_lower = (text or "").lower()
        if "improve" in text_lower:
            color = GREEN
        elif "gira" in text_lower:
            color = RED
        else:
            color = GREY

        requests.append({
            "repeatCell": {
                "range": {
                    "sheetId": worksheet.id,
                    "startRowIndex": row_num - 1,
                    "endRowIndex": row_num,
                    "startColumnIndex": change_col_index,
                    "endColumnIndex": change_col_index + 1,
                },
                "cell": {"userEnteredFormat": {"backgroundColor": color}},
                "fields": "userEnteredFormat.backgroundColor",
            }
        })

    if requests:
        try:
            chunk_size = 200
            for i in range(0, len(requests), chunk_size):
                spreadsheet.batch_update({"requests": requests[i:i + chunk_size]})
        except Exception as e:
            log.warning(f"Could not apply conditional coloring: {e}")


def apply_filter_to_sheet(spreadsheet, worksheet, num_cols):
    try:
        body = {
            "requests": [
                {
                    "setBasicFilter": {
                        "filter": {
                            "range": {
                                "sheetId": worksheet.id,
                                "startRowIndex": 0,
                                "startColumnIndex": 0,
                                "endColumnIndex": num_cols,
                            }
                        }
                    }
                }
            ]
        }
        spreadsheet.batch_update(body)
    except Exception as e:
        log.warning(f"Could not apply filter to '{worksheet.title}': {e}")


# ==============================================================================
# WEEK BOUNDARY HELPERS
# ==============================================================================

def get_week_start(reference_date=None):
    """Monday of the given date's calendar week, as a date object."""
    if reference_date is None:
        reference_date = datetime.now()
    if isinstance(reference_date, datetime):
        reference_date = reference_date.date()
    return reference_date - timedelta(days=reference_date.weekday())


def parse_date_safe(value):
    """call_date column se date nikalta hai, multiple formats handle karte
    hue. None return karta hai agar parse na ho."""
    if not value or str(value).strip() in ("-", ""):
        return None
    value = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    try:
        return pd.to_datetime(value).date()
    except Exception:
        return None


# ==============================================================================
# REASON CACHE (avoid re-calling Gemini for cohorts that didn't change)
# ==============================================================================

def load_reason_cache():
    if os.path.exists(REASON_CACHE_PATH):
        try:
            with open(REASON_CACHE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log.warning(f"Could not read reason cache, starting fresh: {e}")
    return {}


def save_reason_cache(cache):
    try:
        with open(REASON_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log.warning(f"Could not save reason cache: {e}")


def _cohort_cache_key(counsellor_name, week_start_str, valid_texts):
    """Cache key = counsellor + week + hash of the exact set of leakage texts.
    Agar us cohort mein koi nayi not-converted call aati hai (ya text badalta
    hai) to hash badal jayega aur Gemini dobara categorize karega."""
    joined = "||".join(sorted(valid_texts))
    digest = hashlib.md5(joined.encode("utf-8")).hexdigest()
    return f"{counsellor_name}::{week_start_str}::{digest}"


# ==============================================================================
# REASON CATEGORIZATION (Gemini) -- ab action + training script bhi deta hai
# ==============================================================================

def categorize_drop_reasons(ai_client, counsellor_name, leakage_entries, cache):
    """leakage_entries: list of {'text': str, 'link': str}.
    Returns list sorted by count desc:
      [{'category','explanation','actionable_action','training_script',
        'count','pct','sample_links'}]
    Cache-backed: same cohort dobara process nahi hota."""
    valid_entries = [
        e for e in leakage_entries
        if e["text"] and "none" not in e["text"].lower() and "handled" not in e["text"].lower()
    ]
    if not valid_entries:
        return []

    valid_texts = [e["text"] for e in valid_entries]
    cache_key = _cohort_cache_key(counsellor_name, "_", valid_texts)  # week not needed; text-set is enough
    if cache_key in cache:
        return cache[cache_key]

    numbered_text = "\n".join(f"{i+1}. {e['text']}" for i, e in enumerate(valid_entries))

    prompt = f"""
You are analyzing call-drop-off reasons for a sales counsellor named
'{counsellor_name}' at an educational institution. Below is a numbered list
of raw drop-off/leakage descriptions extracted from individual sales calls
that did NOT convert.

{numbered_text}

Group these into 4-6 short, clean category labels (e.g. "High Course Fee",
"Family/Time Commitment Conflict", "Comparing Competitors", "Weak Closing -
No Follow-up Pressure", "Needs to Discuss with Parent/Spouse"). Every one of
the {len(valid_entries)} numbered items must be assigned to exactly one
category.

For EACH category provide:
- "explanation": 1-2 plain-English sentences for a non-technical sales
  manager: what actually happened in these calls and what the counsellor
  failed to do (or what external factor caused it). Concrete, specific to
  the data -- not generic advice.
- "actionable_action": ONE specific, trainable action this counsellor should
  take on their next similar calls to fix this leak (imperative, concrete,
  measurable if possible).
- "training_script": ONE short, ready-to-say Hinglish/English line the
  counsellor can use on the call to handle exactly this resistance.

Return ONLY a valid JSON array, no markdown, in this exact shape.
"item_numbers" MUST be a JSON array of plain integers (e.g. [1, 4, 7]),
never strings:
[
  {{"category": "High Course Fee", "item_numbers": [1, 4, 7],
    "explanation": "Students felt the fee was too high vs the value shown; the counsellor never broke down ROI or mentioned EMI/scholarship before the student disengaged.",
    "actionable_action": "In the first 3 minutes, proactively break the fee into monthly EMI and tie it to a concrete placement/salary outcome before the student raises price.",
    "training_script": "Sir fee ko aise dekhiye - ye roz ka sirf X rupaye hai, aur ek placement aapko ye poora amount 2 mahine mein wapas dila deta hai."}}
]
"""
    try:
        response = ai_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=[prompt],
            config=types.GenerateContentConfig(labels={"app": "counsellors-ai"},
                response_mime_type="application/json",
                temperature=0.1,
            ),
        )
        text = response.text.strip()
        text = re.sub(r"^```(json)?", "", text).strip()
        text = re.sub(r"```$", "", text).strip()
        grouped = json.loads(text)
    except Exception as e:
        log.warning(f"Reason categorization failed for {counsellor_name}: {e}")
        fallback = [{
            "category": "Uncategorized (AI grouping unavailable)",
            "explanation": "AI could not group these calls this run -- raw reasons are in the source sheet.",
            "actionable_action": "-",
            "training_script": "-",
            "count": len(valid_entries),
            "pct": 100.0,
            "sample_links": [e["link"] for e in valid_entries[:3] if e["link"]],
        }]
        return fallback

    total = len(valid_entries)
    results = []
    for group in grouped:
        category = group.get("category", "Unknown")
        explanation = (group.get("explanation") or "-").strip()
        actionable_action = (group.get("actionable_action") or "-").strip()
        training_script = (group.get("training_script") or "-").strip()
        item_numbers_raw = group.get("item_numbers", [])

        item_numbers = []
        for n in item_numbers_raw:
            try:
                item_numbers.append(int(n))
            except (TypeError, ValueError):
                log.warning(f"Skipping unparseable item_number '{n}' for category "
                            f"'{category}' ({counsellor_name})")
                continue

        items = [valid_entries[i - 1] for i in item_numbers if 1 <= i <= total]
        if not items:
            continue
        count = len(items)
        pct = round((count / total) * 100, 1)
        sample_links = [it["link"] for it in items[:3] if it.get("link")]
        results.append({
            "category": category,
            "explanation": explanation,
            "actionable_action": actionable_action,
            "training_script": training_script,
            "count": count,
            "pct": pct,
            "sample_links": sample_links,
        })

    results.sort(key=lambda r: r["count"], reverse=True)
    cache[cache_key] = results
    return results


# ==============================================================================
# CORE DATA LOADING
# ==============================================================================

def load_master_data(g_client):
    source_ss = g_client.open_by_key(SOURCE_SPREADSHEET_ID)
    source_sheet = source_ss.worksheet(SOURCE_TAB_NAME)
    records = source_sheet.get_all_records()
    if not records:
        return pd.DataFrame()

    df = pd.DataFrame(records)
    required = ["counsellor_name", "conversion_tag", "the_drop_off_leakage",
                "ai_status", "recording_link", "call_date"]
    for c in required:
        if c not in df.columns:
            raise RuntimeError(f"Master sheet missing required column: '{c}'")

    df = df[df["ai_status"].astype(str).str.strip().str.upper() == "COMPLETED"].copy()
    # Har row ka calendar-week (call_date se). Jinki date parse na ho unhe
    # cohort analysis se skip karte hain (warna galat week mein chali jayengi).
    df["_call_date"] = df["call_date"].apply(parse_date_safe)
    df["_week_start"] = df["_call_date"].apply(lambda d: get_week_start(d) if d else None)
    df = df[df["_week_start"].notna()].copy()
    return df


# ==============================================================================
# PER-WEEK COHORT AGGREGATION
# ==============================================================================

MAIN_DASHBOARD_HEADERS = [
    "counsellor_name", "week_start_date", "analysis_as_of",
    "total_analyzed_calls", "converted_calls", "dropped_calls", "conversion_rate_pct",
    "top_drop_reason", "calls_dropped_for_this_reason", "pct_for_top_reason",
    "detailed_explanation", "actionable_action", "training_script",
    "change_vs_last_week",
]

FOCUS_HEADERS = [
    "counsellor_name", "week_start_date",
    "total_analyzed_calls", "converted_calls", "dropped_calls", "conversion_rate_pct",
    "prev_week_conversion_rate_pct", "conversion_rate_change", "trend",
    "top_drop_reason", "calls_dropped_for_this_reason",
    "detailed_explanation", "actionable_action", "training_script",
]

DETAILED_HEADERS = [
    "counsellor_name", "week_start_date", "rank", "drop_reason", "what_this_means",
    "actionable_action", "training_script", "count", "pct", "sample_call_links",
]


def build_cohort_snapshots(ai_client, df, analysis_as_of_str, cache):
    """Har (counsellor x calendar-week) cohort ke liye metrics banata hai.
    Returns: main_rows, detailed_rows (dono list-of-dict, week ascending).
    """
    cutoff_week = get_week_start(datetime.now()) - timedelta(weeks=MAX_WEEKS_BACK)
    df = df[df["_week_start"] >= cutoff_week].copy()

    main_rows = []
    detailed_rows = []

    groups = list(df.groupby(["counsellor_name", "_week_start"]))
    # week ascending, phir counsellor -- taaki change_vs_last_week compute ho sake.
    groups.sort(key=lambda kv: (kv[0][0], kv[0][1]))
    log.info(f"Building {len(groups)} (counsellor x week) cohorts (last {MAX_WEEKS_BACK} weeks)...")

    for idx, ((counsellor_name, week_start), group) in enumerate(groups, start=1):
        week_start_str = week_start.strftime("%Y-%m-%d")
        total_calls = len(group)
        converted = int((group["conversion_tag"].astype(str).str.strip() == "Converted (Yes)").sum())
        not_converted_group = group[group["conversion_tag"].astype(str).str.strip() == "Not Converted"]
        dropped_calls = len(not_converted_group)
        conv_rate = round((converted / total_calls) * 100, 1) if total_calls else 0.0

        leakage_entries = [
            {"text": str(row.get("the_drop_off_leakage", "")).strip(),
             "link": str(row.get("recording_link", "")).strip()}
            for _, row in not_converted_group.iterrows()
        ]

        log.info(f"  [{idx}/{len(groups)}] {counsellor_name} | week {week_start_str} "
                 f"| {total_calls} calls, {conv_rate}% conv")
        categorized = categorize_drop_reasons(ai_client, counsellor_name, leakage_entries, cache)

        if categorized:
            top = categorized[0]
            top_reason = top["category"]
            top_count = top["count"]
            top_pct = top["pct"]
            top_expl = top.get("explanation", "-")
            top_action = top.get("actionable_action", "-")
            top_script = top.get("training_script", "-")
        else:
            top_reason = "No drop-off (all converted)" if dropped_calls == 0 else "No drop-off data"
            top_count = 0
            top_pct = 0.0
            top_expl = "-"
            top_action = "-"
            top_script = "-"

        main_rows.append({
            "counsellor_name": counsellor_name,
            "week_start_date": week_start_str,
            "analysis_as_of": analysis_as_of_str,
            "total_analyzed_calls": total_calls,
            "converted_calls": converted,
            "dropped_calls": dropped_calls,
            "conversion_rate_pct": conv_rate,
            "top_drop_reason": top_reason,
            "calls_dropped_for_this_reason": top_count,
            "pct_for_top_reason": top_pct,
            "detailed_explanation": top_expl,
            "actionable_action": top_action,
            "training_script": top_script,
            # change_vs_last_week neeche fill hota hai (poore set ke context se).
        })

        for rank, cat in enumerate(categorized[:3], start=1):
            detailed_rows.append({
                "counsellor_name": counsellor_name,
                "week_start_date": week_start_str,
                "rank": rank,
                "drop_reason": cat["category"],
                "what_this_means": cat.get("explanation", "-"),
                "actionable_action": cat.get("actionable_action", "-"),
                "training_script": cat.get("training_script", "-"),
                "count": cat["count"],
                "pct": cat["pct"],
                "sample_call_links": " | ".join(cat["sample_links"]) if cat["sample_links"] else "-",
            })

    return main_rows, detailed_rows


def compute_change_vs_last_week(main_rows):
    """Har row mein change_vs_last_week bharta hai -- conversion RATE ko us
    counsellor ke pichhle (immediately preceding) week ke rate se compare
    karke. main_rows already week-ascending per counsellor sorted aata hai."""
    last_rate_by_counsellor = {}
    for row in main_rows:
        name = row["counsellor_name"]
        cur_rate = row["conversion_rate_pct"]
        prev = last_rate_by_counsellor.get(name)
        if prev is None:
            row["change_vs_last_week"] = "Pehla week - baseline (no comparison yet)"
        else:
            delta = round(cur_rate - prev, 1)
            if delta > 0:
                row["change_vs_last_week"] = f"Conversion IMPROVE hua ({prev}% -> {cur_rate}%, +{delta})"
            elif delta < 0:
                row["change_vs_last_week"] = f"Conversion GIRA ({prev}% -> {cur_rate}%, {delta})"
            else:
                row["change_vs_last_week"] = f"Same raha ({cur_rate}%)"
        last_rate_by_counsellor[name] = cur_rate


# ==============================================================================
# SHEET WRITE (upsert current cohorts, preserve history)
# ==============================================================================

def upsert_rows(worksheet, existing_records, new_rows, key_fields, headers):
    """(key_fields) ke combination wala row agar pehle se hai to UPDATE, warna
    APPEND. History disturb nahi hoti. Returns list of (row_num, row_dict)."""
    existing_index = {}
    for i, rec in enumerate(existing_records):
        key = tuple(str(rec.get(f, "")).strip() for f in key_fields)
        existing_index[key] = i + 2

    batch_updates = []
    rows_to_append = []
    written_rows = []
    last_col = _col_letter(len(headers))
    next_append_row_num = len(existing_records) + 2

    for row_dict in new_rows:
        key = tuple(str(row_dict.get(f, "")).strip() for f in key_fields)
        row_values = [row_dict.get(h, "") for h in headers]
        if key in existing_index:
            row_num = existing_index[key]
            batch_updates.append({"range": f"A{row_num}:{last_col}{row_num}", "values": [row_values]})
            written_rows.append((row_num, row_dict))
        else:
            rows_to_append.append(row_values)
            written_rows.append((next_append_row_num, row_dict))
            next_append_row_num += 1

    if batch_updates:
        worksheet.batch_update(batch_updates)
        log.info(f"  Updated {len(batch_updates)} existing row(s) in '{worksheet.title}'.")
    if rows_to_append:
        worksheet.append_rows(rows_to_append)
        log.info(f"  Appended {len(rows_to_append)} new row(s) in '{worksheet.title}'.")

    return written_rows


def rebuild_focus_tab(worksheet, main_rows):
    """Focus_5 tab poora derived hai (koi manual data nahi), isliye clear +
    rewrite. Sirf FOCUS_COUNSELLORS, week ascending, week-over-week comparison
    columns ke saath."""
    focus_set = {c.strip() for c in FOCUS_COUNSELLORS}
    focus_rows_src = [r for r in main_rows if r["counsellor_name"].strip() in focus_set]
    focus_rows_src.sort(key=lambda r: (r["counsellor_name"], r["week_start_date"]))

    out_rows = []
    prev_rate_by_counsellor = {}
    for r in focus_rows_src:
        name = r["counsellor_name"]
        cur = r["conversion_rate_pct"]
        prev = prev_rate_by_counsellor.get(name)
        if prev is None:
            prev_str, change_str, trend = "-", "baseline", "BASELINE"
        else:
            delta = round(cur - prev, 1)
            prev_str = f"{prev}%"
            if delta > 0:
                change_str, trend = f"+{delta}", "IMPROVE"
            elif delta < 0:
                change_str, trend = f"{delta}", "GIRA"
            else:
                change_str, trend = "0", "SAME"
        prev_rate_by_counsellor[name] = cur

        out_rows.append([
            name, r["week_start_date"],
            r["total_analyzed_calls"], r["converted_calls"], r["dropped_calls"],
            r["conversion_rate_pct"], prev_str, change_str, trend,
            r["top_drop_reason"], r["calls_dropped_for_this_reason"],
            r["detailed_explanation"], r["actionable_action"], r["training_script"],
        ])

    worksheet.clear()
    worksheet.append_row(FOCUS_HEADERS)
    if out_rows:
        worksheet.append_rows(out_rows)
    log.info(f"  Rebuilt '{worksheet.title}' with {len(out_rows)} focus rows "
             f"({len(focus_set)} counsellors).")

    # trend column ko color de do (IMPROVE green, GIRA red).
    trend_col_index = FOCUS_HEADERS.index("trend")
    color_pairs = [(i + 2, out_rows[i][trend_col_index].lower()) for i in range(len(out_rows))]
    return color_pairs, trend_col_index


# ==============================================================================
# MAIN
# ==============================================================================

def main():
    start_time = time.time()
    log.info("=" * 70)
    log.info("DASHBOARD BUILD STARTED (v2 - per-week cohorts)")
    log.info("=" * 70)

    g_client, drive_service, ai_client = init_services()
    dashboard_ss = get_dashboard_spreadsheet(g_client)
    cache = load_reason_cache()

    main_ws = ensure_tab_exists(dashboard_ss, MAIN_DASHBOARD_TAB, MAIN_DASHBOARD_HEADERS)
    focus_ws = ensure_tab_exists(dashboard_ss, FOCUS_TAB, FOCUS_HEADERS)
    detailed_ws = ensure_tab_exists(dashboard_ss, DETAILED_TAB, DETAILED_HEADERS)

    format_header_row(dashboard_ss, main_ws, len(MAIN_DASHBOARD_HEADERS),
                       header_color={"red": 0.20, "green": 0.40, "blue": 0.70})
    format_header_row(dashboard_ss, focus_ws, len(FOCUS_HEADERS),
                       header_color={"red": 0.45, "green": 0.28, "blue": 0.62})
    format_header_row(dashboard_ss, detailed_ws, len(DETAILED_HEADERS),
                       header_color={"red": 0.18, "green": 0.49, "blue": 0.47})

    apply_filter_to_sheet(dashboard_ss, main_ws, len(MAIN_DASHBOARD_HEADERS))
    apply_filter_to_sheet(dashboard_ss, detailed_ws, len(DETAILED_HEADERS))

    log.info("Loading completed call data from Master_Call_Intelligence...")
    df = load_master_data(g_client)

    if df.empty:
        log.info("No usable completed records found yet. Nothing to build.")
        log.info(f"Dashboard link: {dashboard_ss.url}")
        return

    analysis_as_of_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    main_rows, detailed_rows = build_cohort_snapshots(ai_client, df, analysis_as_of_str, cache)
    save_reason_cache(cache)

    compute_change_vs_last_week(main_rows)

    # --- Main_Dashboard: upsert by (counsellor, week) ---
    log.info("Writing per-week cohorts to Main_Dashboard...")
    existing_main = main_ws.get_all_records()
    written_main = upsert_rows(
        main_ws, existing_main, main_rows,
        key_fields=("counsellor_name", "week_start_date"),
        headers=MAIN_DASHBOARD_HEADERS,
    )
    change_col_index = MAIN_DASHBOARD_HEADERS.index("change_vs_last_week")
    color_change_column(
        dashboard_ss, main_ws,
        [(rn, rd.get("change_vs_last_week", "")) for rn, rd in written_main],
        change_col_index,
    )

    # --- Detailed_Drop_Analysis: upsert by (counsellor, week, rank) ---
    log.info("Writing Detailed_Drop_Analysis...")
    existing_detailed = detailed_ws.get_all_records()
    upsert_rows(
        detailed_ws, existing_detailed, detailed_rows,
        key_fields=("counsellor_name", "week_start_date", "rank"),
        headers=DETAILED_HEADERS,
    )

    # --- Focus_5: full rebuild (derived) ---
    log.info("Rebuilding Focus_5_Counsellors tab...")
    color_pairs, trend_col_index = rebuild_focus_tab(focus_ws, main_rows)
    format_header_row(dashboard_ss, focus_ws, len(FOCUS_HEADERS),
                       header_color={"red": 0.45, "green": 0.28, "blue": 0.62})
    color_change_column(dashboard_ss, focus_ws, color_pairs, trend_col_index)

    elapsed = time.time() - start_time
    log.info("=" * 70)
    log.info(f"DASHBOARD BUILD COMPLETE in {elapsed/60:.1f} min | "
             f"{len(main_rows)} cohort rows | Focus: {', '.join(FOCUS_COUNSELLORS)}")
    log.info(f"Dashboard link: {dashboard_ss.url}")
    log.info("=" * 70)


if __name__ == "__main__":
    main()
