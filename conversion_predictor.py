"""
================================================================================
 CONVERSION PREDICTOR  (ML model trained on existing call analysis data)
================================================================================
SCOPE: Yeh script intelligence_engine.py aur dashboard_builder.py se ALAG
hai, aur unhe touch nahi karta. Yeh sirf PADHTA hai Master_Call_Intelligence
sheet ka data, aur:

1. TRAIN karta hai ek ML model (Random Forest) jo predict karta hai ki
   ek call CONVERT hogi ya nahi - based on call quality scores, student
   persona, objection type, aur counsellor ka historical track record.

2. VALIDATE karta hai model ko - jo data already pata hai (converted ya
   not-converted), us par model ko test karke accuracy/precision/recall
   dikhata hai. Agar accuracy weak hai, script clearly bata degi aur
   predictions par aage nahi badhegi (galat confidence nahi degi).

3. PREDICT karta hai un calls par jo abhi "PENDING" hain - matlab woh
   recent hain (15-din ke andar) aur ERP mein abhi tak nahi aayi, isliye
   intelligence_engine.py ne unhe 'SKIPPED_RECENT' mark karke chhod diya
   tha. Yeh model un calls ke liye ek CONVERSION PROBABILITY deta hai.

4. TIME-BASED FOLLOW-UP RECOMMENDATION deta hai har pending call ke liye -
   call ko kitne din ho gaye hain aur predicted probability ko combine
   karke batata hai: "abhi follow-up karo" / "X din wait karo" / "low
   priority hai par try kar sakte ho" - isse counsellors ko pata chalta
   hai kis lead ko kab follow-up karna hai, taaki conversion maximize ho.

IMPORTANT HONESTY NOTE: Yeh model jitna accha hoga, training data ki
quality aur quantity par depend karta hai. Jab data kam hoga (jaise
~1000 calls), predictions "directionally useful" honge, "100% accurate"
nahi. Is script ka pura focus hai TRANSPARENTLY accuracy dikhana, taaki
business is par overconfidence na kare.

USAGE:
    python conversion_predictor.py

Same credentials JSON file chahiye jo intelligence_engine.py use karti hai.
================================================================================
"""

import project_config as _cfg
import os
import re
import json
import time
import random
import logging
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import gspread
import requests

from sklearn.model_selection import train_test_split, cross_val_predict
from sklearn.base import clone
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import RandomForestClassifier
from sklearn.preprocessing import OneHotEncoder
from sklearn.compose import ColumnTransformer
from sklearn.pipeline import Pipeline
from sklearn.metrics import (
    accuracy_score, precision_score, recall_score, f1_score, fbeta_score,
    confusion_matrix, classification_report, roc_auc_score
)

from google.oauth2 import service_account
from google import genai
from google.genai import types

import call_signals as cs
from pipeline_idempotence import PENDING_CACHE_VERSION, analyze_or_reuse
from counsellor_names import canonical_name
from ai_limits import call_with_deadline, AICallTimeout, AUDIO_HTTP_TIMEOUT_MS, audio_thinking_config
import usage_log
from sheet_safety import append_rows_safe

# ==============================================================================
# CONFIGURATION
# ==============================================================================

CREDENTIALS_JSON_PATH = _cfg.CREDENTIALS_JSON_PATH  # set in project_config.py
SOURCE_SPREADSHEET_ID = _cfg.SOURCE_SPREADSHEET_ID  # set in project_config.py
SOURCE_TAB_NAME = "Master_Call_Intelligence"

# Same dashboard spreadsheet jo dashboard_builder.py use karta hai - predictions
# yahan ek nayi tab mein jayengi, taaki sab management-facing data ek jagah ho.
DASHBOARD_SPREADSHEET_ID = _cfg.DASHBOARD_SPREADSHEET_ID  # set in project_config.py
PREDICTIONS_TAB_NAME = "Conversion_Predictions"
MODEL_REPORT_TAB_NAME = "Model_Accuracy_Report"

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DB_PATH = os.path.join(SCRIPT_DIR, "pipeline_state.db")  # same DB intelligence_engine.py uses
LOG_FILE_PATH = os.path.join(SCRIPT_DIR, "conversion_predictor.log")

# --- CACHES (daily run fast rakhne ke liye -- purana kaam dobara na ho) ---
# 1) Categorization cache: persona/resistance text -> bucket mapping, taaki har
#    run pe saare text dobara Gemini se categorize na ho.
CATEGORY_CACHE_PATH = os.path.join(SCRIPT_DIR, "category_cache.json")
# 2) Pending-analysis cache: file_id -> ek baar ki gayi audio analysis (scores/
#    persona/resistance/what_to_say), taaki wahi pending call ka audio dobara
#    download/analyze na ho. Prediction + timing phir bhi har run fresh banti hai.
PENDING_ANALYSIS_CACHE_PATH = os.path.join(SCRIPT_DIR, "pending_analysis_cache.json")
# Jab bhi analysis prompt/model badle, yeh version bump karo -- purani cache
# apne aap ignore ho jayegi aur calls fresh (naye fields ke saath) analyze hongi.
# Cache format version is shared with intelligence_engine.py.


def _load_json_cache(path):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def _save_json_cache(path, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception as e:
        log.warning(f"Could not save cache {os.path.basename(path)}: {e}")


def _cell(v):
    """Sheet cell ke liye value ko safe scalar banata hai. Gemini kabhi list/dict
    return kar de to gspread crash ho jaata hai -- yahan usse string bana dete hain."""
    if isinstance(v, (list, tuple)):
        return " | ".join(str(x).strip() for x in v if str(x).strip())
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    if v is None:
        return "-"
    return v


def clean_phone(raw):
    """Kisi bhi phone string ko 10-digit key mein normalize karta hai."""
    digits = re.sub(r"\D", "", str(raw))
    return digits[-10:] if len(digits) >= 10 else None


def extract_phone_from_filename(file_name):
    """Wahi logic jo intelligence_engine.py use karta hai -- filename se 10-digit
    phone (year-jaise blocks skip). Pending calls ka phone nikaalne ke liye."""
    for block in re.findall(r"\d+", str(file_name)):
        if len(block) >= 10 and not block.startswith("20"):
            return block[-10:]
    return None

# Business constraint: programs OFFLINE hain -- AI kabhi online lecture/recording/
# online suvidha suggest na kare (kyunki hai hi nahi).
OFFLINE_ONLY_RULE = _cfg.FACTS_GUARDRAIL  # set in project_config.py

GEMINI_MODEL = _cfg.GEMINI_MODEL  # set in project_config.py
GEMINI_LOCATION = _cfg.GEMINI_LOCATION  # set in project_config.py

# Minimum accuracy threshold - agar model isse kam accurate hai, hum
# predictions generate nahi karenge (overconfidence avoid karne ke liye).
MIN_ACCEPTABLE_ACCURACY = 0.82
MIN_TRAINING_SAMPLES_PER_CLASS = 30  # bahut kam data ho to training hi skip karo

# --- LABEL HONESTY (load_labeled_data me wajah detail me likhi hai) ---
# MATURITY_DAYS: call ke itne din baad uska outcome "final" maana jaata hai --
#   yaani conversion tabhi ginte hain jab joining call ke itne din ke andar ho.
#   Business rule = 15 din (wahi buffer jo intelligence_engine SKIPPED_RECENT
#   ke liye use karta hai). Isse 92.3% conversions capture hoti hain.
#
#   Verify kiya (asli data, 2026-09-08) ki 15 din se koi jhukav nahi aata --
#   lagataar 15-din windows (naya -> purana):
#        25.9%  21.6%  26.5%  27.2%  27.2%
#   Sabse NAYI window purani walon ke barabar hai, neeche nahi -- matlab 15 din
#   kaafi hai. (Bias asli me FIXED HORIZON hataata hai; buffer ka kaam sirf itna
#   hai ki label maujood ho jaaye, aur wo 15 din pe ho hi jaata hai + erp_resync
#   roz late conversions theek karta rehta hai.)
#
# PRE_ENROLLED_TOLERANCE: joining call se itne din pehle tak ho to bhi usi call
#   ka closing maan lete hain; usse zyada pehle = student pehle se joined tha
#   (service call, conversion nahi).
MATURITY_DAYS = _cfg.MATURITY_DAYS  # set in project_config.py
PRE_ENROLLED_TOLERANCE = 2

# --- MODEL HEALTH GATE ---
# Purana gate raw accuracy pe tha, jo imbalanced data pe jhoothi tasalli deta
# hai (sabko "No" bol ke bhi 75% aa jaata hai). Asli sawaal: model "always No"
# se BEHTAR hai ya nahi. Isliye gate lift pe hai:
#   MIN_AUC              -- model converts ko not-converts se alag kar paata hai?
#   MIN_PRECISION_LIFT   -- "Yes" bolne pe base-rate se kitna behtar? 1.0 = koi
#                           fayda nahi (yahi live me ho raha tha: precision
#                           25.8% vs base rate 25.1%).
MIN_AUC = 0.60
MIN_PRECISION_LIFT = 1.25

# Threshold tuning me minimum precision floor -- "Yes" ka matlab hona chahiye.
# base_rate * is factor se neeche precision wala threshold nahi chunte.
THRESHOLD_MIN_PRECISION_LIFT = 1.4

# Train/serve skew audit: jo feature training aur live data me itna alag behave
# kare, use model se NIKAAL dete hain. Yahi cheez pehle chup-chaap model tod
# rahi thi (AI ke pitch scores: training me converted 8.18 vs not 4.42, par live
# me p10=p90=7.0 -- yaani live me koi information hi nahi).
SKEW_DROP_THRESHOLD = 0.25

# 5 focus counsellors (focus_config.py se). Model TRAIN to saare labeled data
# par hota hai (accuracy ke liye), lekin PENDING calls par prediction sirf in
# focus counsellors ke liye -- taaki saare 3000+ pending audio files download/
# analyze na ho (bahut mehenga + slow). Experiment inhi 5 par hai.
from focus_config import FOCUS_COUNSELLORS
PREDICT_ONLY_FOCUS = False  # ab SARE counsellors pe prediction (focus 5 nahi)

# Safety guardrail: ek run mein max itni pending calls hi analyze karo (cost/
# time cap). Isse zyada hui to sabse purani (deadline ke sabse nazdeek) wali
# pehle -- aur log mein clearly bata dete hain kitni chhoot gayi.
# Pending calls (inside the 15-day window) are analysed ONCE, when first seen.
# This is not extra cost: when the call later leaves the window,
# intelligence_engine reuses this same analysis for its Master row instead of
# calling Gemini again. Without it, new calls could never be predicted.
ANALYZE_PENDING_CALLS = True

# Old Conversion_Insights tab (Hinglish, duplicated the Overview, extra AI cost).
BUILD_INSIGHTS_TAB = False

# Learning loop: every prediction stores the exact features the model saw.
# Once enough of those calls have a real result, the model is retrained on
# them (same blind analysis as live calls = no train/live mismatch).
LIVE_MODEL_MIN_ROWS = 300
LIVE_MODEL_MIN_CONVERTS = 40

# "Likely To Join" is only shown when live results prove the model beats
# guessing; otherwise the sheet shows the follow-up priority only.
RELIABLE_MIN_RESOLVED = 200

MAX_PENDING_TO_PREDICT = 800  # batched: ek run mein max itni; cache + daily runs se poora backlog cover

RANDOM_SEED = 42

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/drive",  # pending calls ka audio Drive se download karne ke liye
]

# Google Sheets API kabhi-kabhi bina wajah 503 ("service is currently
# unavailable") ya 429 (rate limit) de deta hai -- ek hi retry pe theek ho
# jaata hai. Pehle ek aisi hichki poora predictor run gira deti thi
# (open_by_key pe crash, log mein sirf "Services initialized" ke baad
# sannata). Isliye har Sheets call ab backoff ke saath retry hoti hai --
# same tarah jaise intelligence_engine.py mein hota hai.
SHEETS_MAX_ATTEMPTS = 5
SHEETS_BASE_BACKOFF_SECONDS = 4
SHEETS_MAX_BACKOFF_SECONDS = 60
SHEETS_RETRY_STATUS_CODES = {429, 500, 502, 503, 504}

# ==============================================================================
# LOGGING
# ==============================================================================

def setup_logging():
    logger = logging.getLogger("conversion_predictor")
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
# SHEETS RETRY (transient 503/429 se bachao)
# ==============================================================================

def _sheets_backoff_sleep(attempt, reason=""):
    delay = min(SHEETS_BASE_BACKOFF_SECONDS * (2 ** attempt), SHEETS_MAX_BACKOFF_SECONDS)
    delay = delay * (0.7 + random.random() * 0.6)  # jitter
    log.warning(f"Sheets backoff {delay:.1f}s ({reason}) [attempt {attempt + 1}/{SHEETS_MAX_ATTEMPTS}]")
    time.sleep(delay)


_sheets_retry_installed = False


def install_sheets_retry():
    """gspread ki har HTTP request ko retry-wala bana deta hai (ek hi jagah,
    taaki koi bhi sheet read/write call site badalna na pade). Sirf transient
    errors retry hote hain -- 503/429/500/502/504 aur network drop (WinError
    10054 wala connection reset). 404/403 jaisi asli galtiyan turant raise
    hoti hain, unhe retry karne ka koi matlab nahi."""
    global _sheets_retry_installed
    if _sheets_retry_installed:
        return
    from gspread.http_client import HTTPClient

    original_request = HTTPClient.request

    def request_with_retry(self, *args, **kwargs):
        last_error = None
        for attempt in range(SHEETS_MAX_ATTEMPTS):
            try:
                return original_request(self, *args, **kwargs)
            except gspread.exceptions.APIError as e:
                if getattr(e, "code", None) not in SHEETS_RETRY_STATUS_CODES:
                    raise
                last_error = e
                reason = f"Sheets API {e.code}"
            except (requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout,
                    requests.exceptions.ChunkedEncodingError) as e:
                last_error = e
                reason = f"network: {str(e)[:60]}"
            if attempt == SHEETS_MAX_ATTEMPTS - 1:
                break
            _sheets_backoff_sleep(attempt, reason)
        log.error(f"Sheets call {SHEETS_MAX_ATTEMPTS} attempts ke baad bhi fail: {last_error}")
        raise last_error

    HTTPClient.request = request_with_retry
    _sheets_retry_installed = True


# ==============================================================================
# SERVICE INIT
# ==============================================================================

def init_services():
    install_sheets_retry()
    creds = service_account.Credentials.from_service_account_file(CREDENTIALS_JSON_PATH, scopes=SCOPES)
    g_client = gspread.authorize(creds)
    ai_client = genai.Client(
        vertexai=True,
        project=creds.project_id,
        location=GEMINI_LOCATION,
        credentials=creds,
        # Per-request timeout; ai_limits also puts a hard deadline on each
        # audio analysis so one stuck recording can never stall the run.
        http_options=types.HttpOptions(timeout=AUDIO_HTTP_TIMEOUT_MS),  # milliseconds
    )
    usage_log.instrument(ai_client, "conversion_predictor")
    log.info("Services initialized (Sheets, Vertex AI).")
    return g_client, ai_client


def ensure_tab_exists(spreadsheet, tab_name, headers, rows=2000, cols=20):
    try:
        ws = spreadsheet.worksheet(tab_name)
        existing_header = ws.row_values(1)
        if not existing_header:
            ws.append_row(headers)
        return ws
    except gspread.exceptions.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=tab_name, rows=rows, cols=cols)
        ws.append_row(headers)
        return ws


def archive_remarks_before_overwrite(ss, ws, id_cols, remarks_col, history_tab, history_headers):
    """Sheet ko clear+rebuild karne se PEHLE call hoti hai. Jo bhi 'remarks_col'
    mein manually bhara gaya tha usse [date] + id_cols + [remark] ke roop mein
    history_tab mein append kar deta hai, taaki overwrite hone se pehle koi
    remark kabhi na khoye. Agar column abhi khaali/nahi bana to kuch nahi hota."""
    try:
        existing_rows = ws.get_all_records()
    except Exception as e:
        log.warning(f"Purani rows padhne mein dikkat ({ws.title}): {e} -- remarks archive skip.")
        return
    if not existing_rows:
        return

    today = datetime.now().strftime("%Y-%m-%d")
    to_archive = []
    for row in existing_rows:
        remark = str(row.get(remarks_col, "")).strip()
        if not remark:
            continue
        id_vals = [str(row.get(c, "")).strip() for c in id_cols]
        to_archive.append([today] + id_vals + [remark])

    if to_archive:
        hist_ws = ensure_tab_exists(ss, history_tab, history_headers)
        hist_ws.append_rows(to_archive)
        log.info(f"{len(to_archive)} remark(s) archived to '{history_tab}' before overwrite.")


# ==============================================================================
# DATA LOADING
# ==============================================================================

def load_labeled_data(g_client):
    """Master_Call_Intelligence se saari COMPLETED rows padhta hai jinka
    conversion_tag pata hai (Converted ya Not Converted) - yehi training
    data hai. 'SKIPPED_RECENT' jaisi pending calls yahan nahi aati (unke
    paas abhi label nahi hai).

    LABEL SAFAI (yahan do asli gadbad theek hoti hain):

    1. SERVICE CALLS -- ERP match phone se hota hai, to jis student ne PEHLE se
       admission le liya tha, usko dobara ki gayi call bhi "Converted (Yes)" ban
       jaati thi. Asli data me aisi {n} calls mili jinme joining_date call se
       PEHLE ka hai (ek case me 581 din pehle!). Wo calls kisi conversion ki
       wajah nahi thi -- model unse ulta seekhta tha ("aisi baat karo aur convert
       ho jaayega") aur counsellor ka rate bhi jhoothmoot badhta tha.
       -> `_pre_enrolled` mark karke training se bahar.

    2. ERP FINAL LABEL -- the ERP/master conversion tag is the outcome used for
       training. The 15-day buffer controls when a call becomes eligible for a
       final label; it does not discard a conversion that ERP reports later."""
    source_ss = g_client.open_by_key(SOURCE_SPREADSHEET_ID)
    source_sheet = source_ss.worksheet(SOURCE_TAB_NAME)
    records = source_sheet.get_all_records()
    if not records:
        return pd.DataFrame()

    df = pd.DataFrame(records)
    required = ["counsellor_name", "conversion_tag", "objection_handling_score",
                "closing_skill_score", "overall_pitch_score", "student_persona",
                "core_resistance", "ai_status", "call_date", "recording_link"]
    for c in required:
        if c not in df.columns:
            raise RuntimeError(f"Master sheet missing required column: '{c}'")

    df = df[df["ai_status"].astype(str).str.strip().str.upper() == "COMPLETED"].copy()
    df["counsellor_name"] = df["counsellor_name"].map(canonical_name)
    # Sirf woh rows jinka label pata hai (training ke liye)
    df = df[df["conversion_tag"].isin(["Converted (Yes)", "Not Converted"])].copy()
    if df.empty:
        return df

    df["_call_dt"] = pd.to_datetime(df["call_date"].astype(str), errors="coerce")
    if "joining_date" in df.columns:
        s = df["joining_date"].astype(str).str.strip()
        # ERP "21 Aug 2026" bhejta hai; baaki formats ke liye general fallback
        df["_join_dt"] = pd.to_datetime(s, errors="coerce", format="%d %b %Y").fillna(
            pd.to_datetime(s, errors="coerce"))
    else:
        df["_join_dt"] = pd.NaT
    df["_lag_days"] = (df["_join_dt"] - df["_call_dt"]).dt.days

    is_conv = df["conversion_tag"] == "Converted (Yes)"
    df["_pre_enrolled"] = is_conv & (df["_lag_days"] < -PRE_ENROLLED_TOLERANCE)
    # ERP is the source of truth: if the number is present in ERP, the call is
    # converted even when the ERP row arrived after the 15-day buffer. The
    # buffer controls when a call becomes eligible for a final label; it does
    # not turn a later ERP conversion back into a loss.
    df["_conv_final"] = is_conv

    n_pre = int(df["_pre_enrolled"].sum())
    n_late = int((is_conv & (df["_lag_days"] > MATURITY_DAYS)).sum())
    if n_pre:
        log.info(f"Label safai: {n_pre} call(s) me student PEHLE se joined tha "
                 f"(service call, conversion nahi) -- training se hata diya.")
    if n_late:
        log.info(f"Label safai: {n_late} conversion call ke {MATURITY_DAYS} din baad "
                 f"ERP me aayi -- final ERP label ke roop me Converted rakhi gayi.")
    df = df[~df["_pre_enrolled"]].copy()
    return df


def load_pending_calls_from_state_db():
    """intelligence_engine.py ka SQLite state DB padhta hai - woh files
    dhundta hai jo 'SKIPPED_RECENT' status mein hain (matlab: recent hain,
    15-din ke andar, aur ERP mein abhi tak nahi dikhi - isliye abhi tak
    Converted/Not-Converted label nahi mila). Yahi hamari "predict karne
    layak" calls hain."""
    if not os.path.exists(STATE_DB_PATH):
        log.warning(f"State DB not found at {STATE_DB_PATH} - cannot load pending calls.")
        return pd.DataFrame()

    conn = sqlite3.connect(STATE_DB_PATH)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(file_status)").fetchall()]
        if "created_time" not in cols:   # added by the 2026-10 update
            conn.execute("ALTER TABLE file_status ADD COLUMN created_time TEXT")
            conn.commit()
        # No-phone waali files (jaise date-named Google Docs "2nd July") exclude
        # karo -- woh asli downloadable audio nahi hoti aur ERP se resolve bhi
        # nahi ho sakti (no phone). Sirf asli recent CALLS chahiye.
        query = """
            SELECT file_id, file_name, counsellor_name, rec_link, updated_at,
                   created_time
            FROM file_status
            WHERE status = 'SKIPPED_RECENT'
              AND (last_error IS NULL OR last_error = ''
                   OR last_error NOT LIKE '%phone%')
        """
        df = pd.read_sql_query(query, conn)
    finally:
        conn.close()

    if df.empty:
        return df

    df["counsellor_name"] = df["counsellor_name"].map(canonical_name)
    # Only calls still inside the 15-day window (older ones get their real
    # result from intelligence_engine). created_time is filled by the engine.
    created = pd.to_datetime(df["created_time"], errors="coerce", utc=True)
    age = (pd.Timestamp.now(tz="UTC") - created).dt.days
    df = df[created.isna() | (age <= MATURITY_DAYS)].copy()
    total_pending = len(df)

    # Sirf focus counsellors ke pending calls predict karo (warna saare 69
    # counsellors ke 3000+ audio files download/analyze ho jaayenge = ghante +
    # bahut cost). Model waise bhi saare labeled data par train hota hai.
    if PREDICT_ONLY_FOCUS:
        focus = {c.strip() for c in FOCUS_COUNSELLORS}
        df = df[df["counsellor_name"].astype(str).str.strip().isin(focus)].copy()
        log.info(f"Pending calls: {total_pending} total -> {len(df)} for "
                 f"{len(focus)} focus counsellors (PREDICT_ONLY_FOCUS=True).")

    # Guardrail: agar phir bhi cap se zyada, sabse purani (deadline ke sabse
    # nazdeek) wali pehle lo. Silent truncation se bachne ke liye log karo.
    if len(df) > MAX_PENDING_TO_PREDICT:
        df = df.sort_values("created_time", na_position="first").head(MAX_PENDING_TO_PREDICT).copy()
        log.warning(f"Pending calls capped at MAX_PENDING_TO_PREDICT="
                    f"{MAX_PENDING_TO_PREDICT}. Oldest calls prioritized; remaining "
                    "calls wait for a later run.")

    return df


# ==============================================================================
# PREDICTION TRACKING (the learning loop -- predicted vs. later-known actual)
# ==============================================================================
# Jab hum ek PENDING (15-din-buffer) call par prediction karte hain, uska pata
# nahi hota ki wo convert hui ya nahi. Yahan hum har prediction ko SAVE karte
# hain (recording_link key ke saath). Baad mein jab wahi call 15 din poore
# hone par Master_Call_Intelligence mein REAL label ke saath aa jaati hai, hum
# predicted vs actual COMPARE karke record kar lete hain. Isse do fayde:
#   1. Real-world accuracy over time dikhti hai (train/test accuracy nahi,
#      genuinely production predictions kitni sahi nikli).
#   2. Model har run naye labeled data (in resolved calls samet) par retrain
#      hota hai -- to jaise data badhta hai, model behtar hota jaata hai.
# Original prediction ko overwrite nahi karte (INSERT OR IGNORE) taaki
# evaluation fair rahe.

PREDICTION_TRACKING_TAB_NAME = "Prediction_Tracking"
PREDICTION_TRACKING_HEADERS = [
    "recording_link", "counsellor_name", "file_name",
    "predicted_probability", "predicted_outcome", "predicted_at",
    "actual_outcome", "was_correct", "resolved_at", "status",
]


def init_prediction_log():
    conn = sqlite3.connect(STATE_DB_PATH)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS prediction_log (
                recording_link TEXT PRIMARY KEY,
                counsellor_name TEXT,
                file_name TEXT,
                predicted_probability REAL,
                predicted_outcome TEXT,
                predicted_at TEXT,
                actual_outcome TEXT,
                was_correct INTEGER,
                resolved_at TEXT
            )
        """)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(prediction_log)").fetchall()]
        if "features_json" not in cols:
            conn.execute("ALTER TABLE prediction_log ADD COLUMN features_json TEXT")
        if "model_kind" not in cols:
            conn.execute("ALTER TABLE prediction_log ADD COLUMN model_kind TEXT")
        conn.commit()
    finally:
        conn.close()


def record_prediction(recording_link, counsellor_name, file_name, probability,
                      predicted_outcome, predicted_at, features=None, model_kind=""):
    """Ek prediction save karta hai. INSERT OR IGNORE: agar is call ki
    prediction pehle se hai, purani (original) hi rehne deta hai."""
    if not recording_link:
        return
    init_prediction_log()
    conn = sqlite3.connect(STATE_DB_PATH)
    try:
        conn.execute("""
            INSERT OR IGNORE INTO prediction_log
                (recording_link, counsellor_name, file_name, predicted_probability,
                 predicted_outcome, predicted_at, features_json, model_kind)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (recording_link, counsellor_name, file_name, float(probability),
              predicted_outcome, predicted_at,
              json.dumps(features, default=str) if features else None, model_kind))
        conn.commit()
    finally:
        conn.close()


def resolve_predictions(labeled_df):
    """Un predictions ko close karta hai jinka ab REAL label pata chal gaya
    hai (call Master mein Converted/Not Converted ke saath aa gayi). Returns
    (newly_resolved_count, tracking_rows) -- tracking_rows sheet ke liye."""
    init_prediction_log()

    # recording_link -> real conversion_tag (sirf labeled Master rows se)
    link_to_label = {}
    for _, r in labeled_df.iterrows():
        link = str(r.get("recording_link", "")).strip()
        tag = str(r.get("conversion_tag", "")).strip()
        if link and tag in ("Converted (Yes)", "Not Converted"):
            link_to_label[link] = tag

    conn = sqlite3.connect(STATE_DB_PATH)
    newly_resolved = 0
    try:
        cur = conn.execute("""
            SELECT recording_link, predicted_outcome
            FROM prediction_log
            WHERE actual_outcome IS NULL
        """)
        unresolved = cur.fetchall()
        resolved_at = datetime.now().strftime("%Y-%m-%d %H:%M")
        for link, predicted_outcome in unresolved:
            actual = link_to_label.get(str(link).strip())
            if actual is None:
                continue
            was_correct = 1 if actual == predicted_outcome else 0
            conn.execute("""
                UPDATE prediction_log
                SET actual_outcome = ?, was_correct = ?, resolved_at = ?
                WHERE recording_link = ?
            """, (actual, was_correct, resolved_at, link))
            newly_resolved += 1
        conn.commit()

        rows = conn.execute("""
            SELECT recording_link, counsellor_name, file_name, predicted_probability,
                   predicted_outcome, predicted_at, actual_outcome, was_correct, resolved_at
            FROM prediction_log
            ORDER BY (actual_outcome IS NULL) DESC, resolved_at DESC, predicted_at DESC
        """).fetchall()
    finally:
        conn.close()

    tracking_rows = []
    for row in rows:
        (link, name, fname, prob, pred_out, pred_at, actual, correct, res_at) = row
        if actual is None:
            status = "PENDING (awaiting real outcome)"
            correct_str = "-"
            actual_str = "-"
            res_str = "-"
        else:
            status = "RESOLVED"
            correct_str = "YES" if correct == 1 else "NO"
            actual_str = actual
            res_str = res_at or "-"
        tracking_rows.append([
            link, name, fname, round(prob, 3) if prob is not None else "-",
            pred_out, pred_at, actual_str, correct_str, res_str, status,
        ])

    return newly_resolved, tracking_rows


def real_world_metrics(only_with_features=False):
    """prediction_log se ASLI production performance -- yeh sabse zaroori number
    hai, test-set accuracy se bahut zyada.

    Yahi metric purani gadbad pakadta hai: is repo ke live data pe accuracy 49%
    thi jabki "sabko No bol do" se 74.9% aati, aur "Yes" ki precision 25.8% thi
    jabki base rate hi 25.1% hai -- matlab prediction se zero fayda. Report me
    ye pehle nahi dikhta tha (sirf Prediction_Tracking me ek raw accuracy thi),
    isliye kisi ko pata nahi chala."""
    if not os.path.exists(STATE_DB_PATH):
        return {}
    conn = sqlite3.connect(STATE_DB_PATH)
    try:
        rows = conn.execute("""
            SELECT predicted_outcome, actual_outcome, COUNT(*)
            FROM prediction_log
            WHERE actual_outcome IS NOT NULL AND actual_outcome != ''
            """ + (" AND features_json IS NOT NULL " if only_with_features else "") + """
            GROUP BY 1, 2
        """).fetchall()
        probs = conn.execute("""
            SELECT predicted_probability, actual_outcome = 'Converted (Yes)'
            FROM prediction_log
            WHERE actual_outcome IS NOT NULL AND actual_outcome != ''
            """ + (" AND features_json IS NOT NULL " if only_with_features else "")).fetchall()
    except Exception:
        return {}
    finally:
        conn.close()

    total = sum(r[2] for r in rows)
    if not total:
        return {}
    YES = "Converted (Yes)"
    correct = sum(n for p, a, n in rows if p == a)
    actual_yes = sum(n for p, a, n in rows if a == YES)
    pred_yes = sum(n for p, a, n in rows if p == YES)
    caught = sum(n for p, a, n in rows if a == YES and p == YES)
    base = actual_yes / total
    prec = (caught / pred_yes) if pred_yes else 0.0
    return {
        "rw_resolved": total,
        "rw_accuracy": round(100 * correct / total, 1),
        "rw_baseline_always_no": round(100 * (1 - base), 1),
        "rw_base_rate": round(100 * base, 1),
        "rw_recall": round(100 * caught / actual_yes, 1) if actual_yes else 0.0,
        "rw_precision": round(100 * prec, 1),
        "rw_precision_lift": round(prec / base, 2) if base else 0.0,
        "rw_predicted_yes": pred_yes,
        "rw_auc": _auc(probs),
    }


def _auc(prob_label_pairs):
    """Ranking quality of past predictions: 0.5 = coin toss, 1.0 = perfect."""
    pos = [p for p, y in prob_label_pairs if y and p is not None]
    neg = [p for p, y in prob_label_pairs if not y and p is not None]
    if not pos or not neg:
        return None
    try:
        y = [1] * len(pos) + [0] * len(neg)
        return round(float(roc_auc_score(y, pos + neg)), 3)
    except Exception:
        return None


def load_live_training_table():
    """Resolved predictions that stored their features -> training table.
    These features came from the same blind analysis used for live calls."""
    if not os.path.exists(STATE_DB_PATH):
        return pd.DataFrame()
    init_prediction_log()
    conn = sqlite3.connect(STATE_DB_PATH)
    try:
        rows = conn.execute("""
            SELECT recording_link, counsellor_name, predicted_at, actual_outcome, features_json
            FROM prediction_log
            WHERE actual_outcome IS NOT NULL AND features_json IS NOT NULL
        """).fetchall()
    finally:
        conn.close()
    recs = []
    for link, name, at, actual, fj in rows:
        try:
            f = json.loads(fj)
        except (TypeError, ValueError):
            continue
        f.update({
            "recording_link": link, "counsellor_name": name,
            "student_persona": f.get("persona_bucket", "-"),
            "core_resistance": f.get("resistance_bucket", "-"),
            "_call_dt": pd.to_datetime(at, errors="coerce"),
            "target": 1 if actual == "Converted (Yes)" else 0,
        })
        recs.append(f)
    return pd.DataFrame(recs)


def write_prediction_tracking(dashboard_ss, tracking_rows):
    ws = ensure_tab_exists(dashboard_ss, PREDICTION_TRACKING_TAB_NAME, PREDICTION_TRACKING_HEADERS)
    ws.clear()
    ws.append_row(PREDICTION_TRACKING_HEADERS)

    resolved = [r for r in tracking_rows if r[-1] == "RESOLVED"]
    correct = [r for r in resolved if r[7] == "YES"]
    # One clean table (no summary rows mixed in) so it exports to Excel as-is.
    # The accuracy summary lives at the top of Model_Accuracy_Report.
    append_rows_safe(ws, tracking_rows)

    log.info(f"Prediction tracking written: {len(resolved)} resolved, "
             f"{len(correct)} correct "
             f"({(len(correct)/len(resolved)*100):.1f}% real-world accuracy)"
             if resolved else "Prediction tracking written: none resolved yet.")



# ==============================================================================
# FEATURE ENGINEERING: CATEGORIZE FREE-TEXT FIELDS VIA GEMINI
# ==============================================================================
# student_persona aur core_resistance free-text hain (har row ka wording
# unique hai) - isse seedha ML model mein daalna useless hai, model kabhi
# pattern nahi seekh payega. Isliye Gemini se ek baar in saari unique
# values ko clean buckets mein categorize karwate hain - phir wahi
# bucket-label ko categorical feature ke roop mein model mein use karte hain.

def categorize_text_column_via_gemini(ai_client, unique_values, column_description):
    """unique_values: list of unique free-text strings.
    Returns: dict {original_value: bucket_label}.
    Bade lists ko chunks mein process karta hai taaki ek prompt bahut bada na ho."""
    if not unique_values:
        return {}

    CHUNK_SIZE = 150
    mapping = {}

    for chunk_start in range(0, len(unique_values), CHUNK_SIZE):
        chunk = unique_values[chunk_start:chunk_start + CHUNK_SIZE]
        numbered = "\n".join(f"{i+1}. {v}" for i, v in enumerate(chunk))

        prompt = f"""
You are cleaning data for a machine learning model. Below is a numbered
list of {len(chunk)} unique free-text values describing {column_description}
from sales call analysis at an educational institution.

{numbered}

Group these into 5-10 short, clean category labels that capture the
underlying meaning (e.g. for student personas: "High-Intent Professional",
"Price-Sensitive Student", "Exam Repeater", "Parent Inquiring for Child";
for resistances: "High Fee Concern", "Time/Schedule Conflict", "Comparing
Competitors", "Needs Family Approval", "Low Genuine Interest").

Return ONLY a valid JSON array, no markdown, no extra text. Each element:
{{"category": "Short Category Name", "item_numbers": [1, 4, 7]}}
"item_numbers" must be a JSON array of plain integers (never strings).
Every number from 1 to {len(chunk)} must appear in exactly one category.
"""
        try:
            response = ai_client.models.generate_content(
                model=GEMINI_MODEL,
                contents=[prompt],
                config=types.GenerateContentConfig(labels={"app": "counsellors-ai"},response_mime_type="application/json", temperature=0.1)
            )
            text = response.text.strip()
            text = re.sub(r"^```(json)?", "", text).strip()
            text = re.sub(r"```$", "", text).strip()
            grouped = json.loads(text)

            for group in grouped:
                category = group.get("category", "Unknown")
                item_numbers_raw = group.get("item_numbers", [])
                for n in item_numbers_raw:
                    try:
                        idx = int(n) - 1
                        if 0 <= idx < len(chunk):
                            mapping[chunk[idx]] = category
                    except (TypeError, ValueError):
                        continue
        except Exception as e:
            log.warning(f"Categorization failed for a chunk of '{column_description}': {e}")
            for v in chunk:
                mapping[v] = "Uncategorized"

    for v in unique_values:
        if v not in mapping:
            mapping[v] = "Uncategorized"

    return mapping


def add_categorical_bucket(ai_client, df, column_name, new_column_name, description):
    """df[column_name] (free text) ko categorize karke df[new_column_name]
    mein clean bucket-labels daal deta hai. CACHED: jo text pehle bucket ho
    chuke, unhe dobara Gemini se categorize nahi karta -- sirf naye values."""
    unique_vals = df[column_name].dropna().astype(str).unique().tolist()

    cache = _load_json_cache(CATEGORY_CACHE_PATH)
    col_cache = cache.get(new_column_name, {})
    to_do = [v for v in unique_vals if v not in col_cache]

    log.info(f"Categorizing '{column_name}': {len(unique_vals)} unique | "
             f"{len(unique_vals) - len(to_do)} cached | {len(to_do)} new to do...")

    if to_do:
        new_map = categorize_text_column_via_gemini(ai_client, to_do, description)
        col_cache.update(new_map)
        cache[new_column_name] = col_cache
        _save_json_cache(CATEGORY_CACHE_PATH, cache)

    df[new_column_name] = df[column_name].astype(str).map(col_cache).fillna("Uncategorized")
    return df, col_cache


def map_unseen_to_known(ai_client, texts, known_buckets, cache_col, description):
    """TRAIN/SERVE SKEW FIX: pending calls ke naye (training me na dikhe) persona/
    resistance texts ko EXISTING training buckets me se ek assign karta hai (naye
    bucket NAHI banata). Warna ye 'Uncategorized' ho jaate the -> model base-rate
    (No) pe gir jaata tha -> live predictions dab jaati thi. CACHED in
    category_cache.json under '<cache_col>__serve'. Returns {text: bucket}."""
    texts = [t for t in texts if t and str(t).strip()]
    if not texts or not known_buckets:
        return {}

    cache = _load_json_cache(CATEGORY_CACHE_PATH)
    serve_key = f"{cache_col}__serve"
    col_cache = cache.get(serve_key, {})
    to_do = [t for t in texts if t not in col_cache]
    log.info(f"Serve-mapping '{cache_col}': {len(texts)} unseen texts | "
             f"{len(texts) - len(to_do)} cached | {len(to_do)} new to map.")

    valid = set(known_buckets)
    bucket_lines = "\n".join(f"- {b}" for b in known_buckets)
    CHUNK = 100
    for start in range(0, len(to_do), CHUNK):
        chunk = to_do[start:start + CHUNK]
        numbered = "\n".join(f"{i+1}. {t}" for i, t in enumerate(chunk))
        prompt = f"""You are mapping new free-text values describing {description}
to an EXISTING fixed set of categories. Do NOT invent new categories.

Existing categories (choose ONLY from these):
{bucket_lines}

New values to map:
{numbered}

For each numbered value, pick the SINGLE best-matching existing category from the
list above. Return ONLY valid JSON (no markdown): {{"1": "Exact Category Name", "2": "..."}}
Every number 1..{len(chunk)} must be present; use only names from the list."""
        try:
            resp = ai_client.models.generate_content(
                model=GEMINI_MODEL, contents=[prompt],
                config=types.GenerateContentConfig(labels={"app": "counsellors-ai"},response_mime_type="application/json", temperature=0.1))
            text = resp.text.strip()
            text = re.sub(r"^```(json)?", "", text).strip()
            text = re.sub(r"```$", "", text).strip()
            d = json.loads(text)
            for k, v in d.items():
                try:
                    idx = int(k) - 1
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(chunk) and v in valid:
                    col_cache[chunk[idx]] = v
        except Exception as e:
            log.warning(f"Serve-mapping chunk failed ({cache_col}): {e}")

    cache[serve_key] = col_cache
    _save_json_cache(CATEGORY_CACHE_PATH, cache)
    return {t: col_cache[t] for t in texts if t in col_cache}


# ==============================================================================
# COUNSELLOR HISTORICAL CONVERSION RATE (leave-one-out, avoids data leakage)
# ==============================================================================

COUNSELLOR_RATE_SMOOTHING = 30   # itne "team-average" calls ka weight mila dete hain


def add_counsellor_conversion_rate(df):
    """Har row ke liye us counsellor ka PICHHLA (us call se pehle ka) conversion
    rate -- smoothing ke saath.

    PEHLE KYA GALAT THA: yeh leave-one-out rate tha, poore dataset se -- matlab
    ek June ki call ka feature August ki calls ke outcome se banta tha. Woh
    FUTURE ka data hai; live prediction ke waqt aisa kuch available nahi hota.
    Isse test-time pe model ko chori ka mauka milta tha (test scores upar,
    real-world neeche). Ab strictly CAUSAL: sirf us call se PEHLE ki calls.

    SMOOTHING (fairness): naye/kam-call counsellor ka rate 0% ya 100% nikal
    aata tha aur model uspe lead ko judge kar deta tha. Ab rate ko team-average
    ki taraf kheencha jaata hai:
        (pichhle converts + m * team_avg) / (pichhli calls + m),  m = 30
    Jitna kam data, utna zyada team-average -- yaani "pata nahi" ka matlab
    "bura" nahi hota."""
    df = df.copy()
    df["_is_converted"] = (df["conversion_tag"] == "Converted (Yes)").astype(int)
    team_avg = float(df["_is_converted"].mean()) if len(df) else 0.3
    m = COUNSELLOR_RATE_SMOOTHING

    # call_date se sort -- phir har counsellor ke andar expanding (sirf pichhla) sum
    order = df["_call_dt"].fillna(pd.Timestamp("2000-01-01"))
    df = df.assign(_ord=order).sort_values(["counsellor_name", "_ord"], kind="mergesort")
    g = df.groupby("counsellor_name")["_is_converted"]
    prior_conv = g.cumsum() - df["_is_converted"]      # is call se pehle ke converts
    prior_n = g.cumcount()                             # is call se pehle ki calls
    df["counsellor_historical_rate"] = (prior_conv + m * team_avg) / (prior_n + m)
    df = df.sort_index()
    df.drop(columns=["_is_converted", "_ord"], inplace=True)
    return df


def counsellor_rate_for_serving(labeled_df, counsellor_name):
    """Live prediction ke waqt counsellor ka rate -- training jaisi hi smoothing
    ke saath, ab tak ki SAARI labeled calls se (jo us waqt 'past' hi hai)."""
    conv = (labeled_df["conversion_tag"] == "Converted (Yes)").astype(int)
    team_avg = float(conv.mean()) if len(labeled_df) else 0.3
    m = COUNSELLOR_RATE_SMOOTHING
    mask = labeled_df["counsellor_name"].astype(str).str.strip() == str(counsellor_name).strip()
    return float((conv[mask].sum() + m * team_avg) / (int(mask.sum()) + m))


# ==============================================================================
# MODEL TRAINING & EVALUATION
# ==============================================================================

# ------------------------------------------------------------------------------
# FEATURES  --  yahan sabse bada badlaav hua hai
# ------------------------------------------------------------------------------
# HATA DIYE GAYE (jaanbujh kar): objection_handling_score, closing_skill_score,
# overall_pitch_score.
#   Wajah: intelligence_engine.py Gemini ko call ka OUTCOME pehle bata deta hai
#   ("map it against the known database status: 'Converted (Yes)'"), isliye ye
#   scores jawab dekh kar bhare hote hain. Asli data:
#        closing_skill -> Converted avg 8.18  vs  Not-Converted avg 4.42
#   Model inhe dekh ke test me 85% accuracy dikhata tha, par live pending calls
#   blind analyze hoti hain jahan ye lagbhag CONSTANT aate hain (p10 = p90 =
#   7.5/7.0/7.2) -- yaani live me teen sabse bade features ki koi value nahi.
#   Nateeja: real-world accuracy 49% aur "Yes" ki precision 25.8% = base rate
#   25.1% = zero information.
#   Ye scores sheet me PADHNE ke liye ab bhi aate hain -- sirf model se hataye.
#
# JODE GAYE: call_signals.py ke blind behavioural signals -- outcome bataye BINA
# call ke factual summary se nikaale gaye. 600 calls pe measure kiya:
#        pitch se pehle zaroorat samjhi   -> +43 pts conversion
#        pakka next step tay hua          -> +29 pts
#        ek pakka batch finalise hua      -> +27 pts
#        follow-up counsellor ne liya     -> +23 pts
#        objection ka jawab nahi diya     -> -16 pts
#   Sirf in signals se AUC 0.827 (balanced sample). Aur ye DONO taraf (training
#   aur live) EK HI tareeke se nikalte hain, isliye skew nahi hota.

# --- FAIRNESS FAISLA (2026-09-08, user ka faisla) ---
# `counsellor_historical_rate` model se JAANBUJH KAR nikala gaya hai, halaanki
# wo measure me sabse bada feature tha (importance 0.19). Wajah: usse prediction
# aadha "call me kya hua" se aur aadha "counsellor kaun hai" se banti thi. Uska
# nateeja self-fulfilling hota hai -- kamzor counsellor ki ACHHI lead bhi "No"
# ban jaati, counsellor use deprioritize karta, aur uska rate wahi phansa
# rehta. Lead ka faisla lead ki call pe hona chahiye.
#
# Keemat naapi gayi (same time-split, same data):
#      ke SAATH : AUC 0.796 | precision 58.6% (1.75x) | recall 68.3%
#      ke BINA  : AUC 0.763 | precision 55.6% (1.66x) | recall 70.8%
# Yaani AUC me sirf 0.033 ka farak, aur recall BEHTAR ho jaata hai. Model ka
# sabse bada feature ab "pitch se pehle student ki zaroorat samjhi" (0.21) hai
# -- jo counsellor ke haath me hai aur jispe wo kal se kaam kar sakta hai.
#
# Counsellor ka record khatam nahi hua -- wo Counsellor_Overview me poore
# numbers ke saath dikhta hai (rate, team se compare, trend). Bas LEAD ka
# faisla usse nahi hota.
USE_COUNSELLOR_RATE_AS_FEATURE = False

BASE_FEATURE_NUMERIC = (["counsellor_historical_rate"] if USE_COUNSELLOR_RATE_AS_FEATURE
                        else []) + ["touchpoint_index"]
BASE_FEATURE_CATEGORICAL = ["persona_bucket", "resistance_bucket"]

FEATURE_NUMERIC = BASE_FEATURE_NUMERIC + cs.SIGNAL_FEATURE_NUMERIC
FEATURE_CATEGORICAL = BASE_FEATURE_CATEGORICAL + cs.SIGNAL_FEATURE_CATEGORICAL

# purane naam se koi cheez toote na, iske liye alias
LEAKY_SCORE_COLUMNS = ["objection_handling_score", "closing_skill_score",
                       "overall_pitch_score"]


def add_touchpoints_feature(df):
    """Har row ke liye: us student (phone) se AB TAK (is call samet) kitni baar
    baat ho chuki hai -- yaani is call ka touchpoint number.

    PEHLE KYA GALAT THA: yeh us phone ki TOTAL recordings ginta tha (poore
    dataset se). Matlab kisi student ki pehli call ko bhi "3 touchpoints" mil
    jaata tha, kyunki aage 2 calls aur hui thi -- wo FUTURE ki jaankari hai, jo
    prediction ke waqt maujood nahi hoti. Ab strictly as-of: sirf is call tak."""
    df = df.copy()
    if "student_phone" in df.columns:
        ph = df["student_phone"].map(clean_phone)
        order = df["_call_dt"].fillna(pd.Timestamp("2000-01-01")) if "_call_dt" in df.columns \
            else pd.Series(range(len(df)), index=df.index)
        tmp = pd.DataFrame({"_ph": ph, "_ord": order})
        # phone ke andar time se sort -> cumulative count (1 = pehli call)
        tmp = tmp.sort_values(["_ph", "_ord"], kind="mergesort")
        idx = tmp.groupby("_ph").cumcount() + 1
        idx = idx.where(tmp["_ph"].astype(bool), 1)      # phone na ho to 1
        df["touchpoint_index"] = idx.reindex(df.index).astype(float).fillna(1.0)
    else:
        df["touchpoint_index"] = 1.0
    return df


def build_training_table(ai_client, df):
    """Raw labeled data ko model-ready table mein convert karta hai:
    persona/resistance categorize karna, counsellor ka pichhla rate,
    touchpoint index, aur BLIND behavioural signals (call_signals.py se).

    Note: purane AI pitch-scores ab model ke features nahi hain (wajah upar
    FEATURE section me likhi hai), par sheet ke liye column bane rehte hain."""
    df = df.copy()
    for col in LEAKY_SCORE_COLUMNS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    df, persona_map = add_categorical_bucket(
        ai_client, df, "student_persona", "persona_bucket",
        "the student's background/persona on a sales call"
    )
    df, resistance_map = add_categorical_bucket(
        ai_client, df, "core_resistance", "resistance_bucket",
        "the primary objection or resistance raised by the student"
    )
    df = add_counsellor_conversion_rate(df)
    df = add_touchpoints_feature(df)   # journey signal: ab tak kitni baar baat hui

    # --- BLIND SIGNALS (yahi ab model ka asli dimaag hai) ---
    if "call_description" in df.columns:
        texts = {idx: desc for idx, desc in zip(df.index, df["call_description"])}
        sig = cs.extract_signals(ai_client, texts)
    else:
        log.warning("Master me 'call_description' nahi mila -- blind signals ke bina "
                    "model bahut kamzor rahega.")
        sig = {}
    sig_rows = pd.DataFrame([cs.signals_to_row(sig.get(idx)) for idx in df.index],
                            index=df.index)
    for c in sig_rows.columns:
        df[c] = sig_rows[c]

    n_known = int(df["signals_known"].sum())
    log.info(f"Blind signals ready: {n_known}/{len(df)} labeled calls me signals nikle.")
    # Jin calls ka summary hi nahi hai unse signal-based model kuch nahi seekh
    # sakta -- unhe rakhne se model "signals_known=0" ko hi ek shortcut bana
    # leta hai. Isliye training sirf signal-wali calls pe (agar kaafi hain).
    if n_known >= 2 * MIN_TRAINING_SAMPLES_PER_CLASS:
        before = len(df)
        df = df[df["signals_known"] == 1.0].copy()
        if before != len(df):
            log.info(f"Training set: {before} -> {len(df)} calls (jinke paas call "
                     f"summary hai; baaki se signals nahi ban sakte).")

    df["target"] = (df["conversion_tag"] == "Converted (Yes)").astype(int)
    return df, persona_map, resistance_map


# ==============================================================================
# TRAIN / SERVE SKEW AUDIT
# ==============================================================================

def audit_feature_skew(train_df, serve_df, feature_numeric, feature_categorical):
    """Har feature ka behaviour training data aur LIVE (pending) data me compare
    karta hai, aur jo bahut alag ho use model se NIKAAL deta hai.

    YEH SABSE ZAROORI GUARD HAI. Purana model isi wajah se chup-chaap fail ho
    raha tha: uske teen sabse bade features (AI pitch scores) training me
    zabardast farak dikhate the par live calls me lagbhag constant aate the --
    aur kisi report me ye baat dikhti hi nahi thi. Ab agar aisa dobara kisi
    feature ke saath ho, wo apne aap bahar ho jaayega aur report me likha
    aayega.

    Returns (kept_numeric, kept_categorical, audit_rows)."""
    audit_rows, drop_num, drop_cat = [], [], []

    for f in feature_numeric:
        if f not in train_df.columns or f not in serve_df.columns:
            continue
        a = pd.to_numeric(train_df[f], errors="coerce").dropna()
        b = pd.to_numeric(serve_df[f], errors="coerce").dropna()
        if a.empty or b.empty:
            continue
        t_mean, s_mean = float(a.mean()), float(b.mean())
        # 0/1 signals -> seedha prevalence ka farak; baaki -> spread se normalise
        binary = set(a.unique()) <= {0.0, 1.0} and set(b.unique()) <= {0.0, 1.0}
        if binary:
            gap = abs(s_mean - t_mean)
        else:
            spread = float(a.std()) or 1.0
            gap = abs(s_mean - t_mean) / spread * 0.5
        drop = gap > SKEW_DROP_THRESHOLD
        # counsellor_historical_rate / touchpoint_index hum khud compute karte
        # hain (AI se nahi aate) -- unme skew ho to report karo par hataao mat,
        # warna model apne sabse bharosemand feature kho dega.
        if f in BASE_FEATURE_NUMERIC:
            drop = False
        if drop:
            drop_num.append(f)
        audit_rows.append([cs.pretty_signal(f) if f.startswith("sig_") else f,
                           round(t_mean, 3), round(s_mean, 3), round(gap, 3),
                           "HATAYA (skew)" if drop else "theek"])

    for f in feature_categorical:
        if f not in train_df.columns or f not in serve_df.columns:
            continue
        a = train_df[f].astype(str).value_counts(normalize=True)
        b = serve_df[f].astype(str).value_counts(normalize=True)
        keys = set(a.index) | set(b.index)
        # total variation distance (0 = bilkul same, 1 = poori tarah alag)
        tvd = 0.5 * sum(abs(float(a.get(k, 0.0)) - float(b.get(k, 0.0))) for k in keys)
        drop = tvd > 0.35
        if drop:
            drop_cat.append(f)
        audit_rows.append([f"{f} (distribution)", "-", "-", round(tvd, 3),
                           "HATAYA (skew)" if drop else "theek"])

    kept_numeric = [f for f in feature_numeric if f not in drop_num]
    kept_categorical = [f for f in feature_categorical if f not in drop_cat]

    if drop_num or drop_cat:
        log.warning(f"Skew audit: {len(drop_num) + len(drop_cat)} feature(s) model se "
                    f"hataye gaye kyunki live data me wo training jaise behave nahi karte:")
        for f in drop_num + drop_cat:
            log.warning(f"    - {cs.pretty_signal(f) if f.startswith('sig_') else f}")
    else:
        log.info("Skew audit: saare features live data me training jaise hi behave "
                 "kar rahe hain (koi feature hataana nahi pada).")
    return kept_numeric, kept_categorical, audit_rows


def train_and_evaluate_model(df, feature_numeric=None, feature_categorical=None):
    """Train/test split karke Random Forest train karta hai, aur clear
    accuracy/precision/recall metrics return karta hai. Yeh function HONEST
    hai - agar data bahut kam hai ya class imbalance bahut zyada hai, woh
    clearly bata deta hai, chhupata nahi.

    Returns: (model, metrics, test_predictions_df) - test_predictions_df
    mein har test-set row ka ACTUAL outcome aur PREDICTED outcome dono
    side-by-side hain, taaki manually verify kiya ja sake ki model genuinely
    sahi predict kar raha hai ya nahi - sirf ek accuracy number par bharosa
    nahi karna padta."""

    class_counts = df["target"].value_counts()
    log.info(f"Class distribution: Converted={class_counts.get(1, 0)}, "
             f"Not Converted={class_counts.get(0, 0)}")

    if class_counts.min() < MIN_TRAINING_SAMPLES_PER_CLASS:
        return None, {
            "trained": False,
            "reason": f"Not enough data - need at least {MIN_TRAINING_SAMPLES_PER_CLASS} "
                      f"examples per class, have {class_counts.min()}. Wait for more calls "
                      f"to be analyzed before training."
        }, None

    feature_numeric = list(feature_numeric or FEATURE_NUMERIC)
    feature_categorical = list(feature_categorical or FEATURE_CATEGORICAL)

    X = df[feature_numeric + feature_categorical]
    y = df["target"]

    # --- TIME-BASED SPLIT (random split ki jagah) ---
    # Asli kaam: AAJ ki calls pe KAL ka outcome predict karna. Random split me
    # August ki calls se seekh ke June ki calls pe test hota tha -- yaani future
    # se past ka jawab. Usse numbers achhe dikhte hain par live me nahi chalte.
    # Ab: purani 80% calls pe train, sabse NAYI 20% pe test -- bilkul waise
    # jaise live me hota hai.
    if "_call_dt" in df.columns and df["_call_dt"].notna().sum() > len(df) * 0.8:
        order = df["_call_dt"].fillna(pd.Timestamp("2000-01-01")).sort_values().index
        split_at = int(len(order) * 0.8)
        train_idx, test_idx = order[:split_at], order[split_at:]
        split_kind = "by date: trained on the oldest 80 percent, tested on the newest 20 percent"
        # agar time-split se test me ek hi class bache to fallback
        if y.loc[test_idx].nunique() < 2 or y.loc[train_idx].nunique() < 2:
            train_idx, test_idx = None, None
            split_kind = "random split (the date split left only one outcome in the test set)"
    else:
        train_idx = test_idx = None
        split_kind = "random split (many calls have no call date)"

    if train_idx is None:
        X_train, X_test, y_train, y_test = train_test_split(
            X, y, test_size=0.2, random_state=RANDOM_SEED, stratify=y)
    else:
        X_train, X_test = X.loc[train_idx], X.loc[test_idx]
        y_train, y_test = y.loc[train_idx], y.loc[test_idx]
    log.info(f"Split: {split_kind} | train {len(X_train)}, test {len(X_test)}")

    preprocessor = ColumnTransformer(transformers=[
        ("num", "passthrough", feature_numeric),
        ("cat", OneHotEncoder(handle_unknown="ignore"), feature_categorical),
    ])

    base_model = Pipeline(steps=[
        ("preprocess", preprocessor),
        ("classifier", RandomForestClassifier(
            n_estimators=200, max_depth=8, min_samples_leaf=5,
            class_weight="balanced", random_state=RANDOM_SEED
        )),
    ])

    # --- CALIBRATION ---
    # Random Forest ki raw probability sirf "vote share" hoti hai -- 0.45 ka
    # matlab "45% chance" nahi hota. Isliye threshold ka matlab bhi dhundhla ho
    # jaata hai. Isotonic calibration probability ko asli chance ke qareeb laata
    # hai, taaki cutoff ka business matlab ban sake.
    min_class = int(y_train.value_counts().min())
    model = base_model
    if min_class >= 15:
        try:
            model = CalibratedClassifierCV(base_model, method="isotonic",
                                           cv=min(3, min_class))
        except Exception as e:
            log.warning(f"Calibration set up nahi hui ({e}) -- raw model use hoga.")
            model = base_model

    model.fit(X_train, y_train)
    y_proba = model.predict_proba(X_test)[:, 1]

    # --- DECISION THRESHOLD TUNING (+ PRECISION FLOOR) ---
    # Fixed 0.5 cutoff imbalanced data pe zyadatar leads ko "No" bata deta hai.
    # Isliye cutoff TRAINING data ke out-of-fold probabilities pe tune karte hain
    # (test set sirf honest reporting ke liye -> koi leakage nahi).
    #
    # NAYA: sirf F2 (recall-heavy) se tune karna KAAFI NAHI tha. Live me wahi
    # hua ki threshold neeche aa gaya, "Yes" bahut zyada leads pe lag gaya, aur
    # "Yes" ki precision 25.8% reh gayi -- jo base rate 25.1% ke barabar hai,
    # yaani "Yes" ka koi matlab hi nahi bacha. Isliye ab ek PRECISION FLOOR hai:
    # threshold sirf unme se chunte hain jahan precision base-rate se kam se kam
    # 1.4x ho. Counsellor ka bharosa "Yes" pe hona zaroori hai.
    cv_folds = min(5, min_class)
    base_rate = float(y_train.mean())
    precision_floor = min(0.75, base_rate * THRESHOLD_MIN_PRECISION_LIFT)
    decision_threshold = 0.5
    oof = None
    threshold_note = "default 0.5 (tuning nahi ho payi)"
    if cv_folds >= 2:
        try:
            oof = cross_val_predict(model, X_train, y_train, cv=cv_folds,
                                    method="predict_proba")[:, 1]
            candidates = []
            for t in [i / 100 for i in range(10, 91)]:
                p = (oof >= t).astype(int)
                if p.sum() == 0:
                    continue
                prec = precision_score(y_train, p, zero_division=0)
                f2 = fbeta_score(y_train, p, beta=2, zero_division=0)
                candidates.append((t, prec, f2))
            ok = [c for c in candidates if c[1] >= precision_floor]
            if ok:
                best = max(ok, key=lambda c: c[2])
                threshold_note = (f"F2-best jahan precision >= {precision_floor:.0%} "
                                  f"(base rate {base_rate:.0%} ka "
                                  f"{THRESHOLD_MIN_PRECISION_LIFT}x)")
            elif candidates:
                best = max(candidates, key=lambda c: c[2])
                threshold_note = ("precision floor koi threshold pe nahi mila -- "
                                  "F2-best liya (model kamzor hai, report dekho)")
                log.warning("Koi bhi threshold precision floor tak nahi pahuncha -- "
                            "model ka 'Yes' abhi kamzor hai.")
            else:
                best = (0.5, 0.0, 0.0)
            decision_threshold = best[0]
            log.info(f"Tuned decision threshold = {decision_threshold:.2f} "
                     f"(OOF precision {best[1]:.1%}, F2 {best[2]:.3f}) -- {threshold_note}")
        except Exception as e:
            log.warning(f"Threshold tuning failed, using 0.5: {e}")

    # Training pe is threshold se kitne % leads "Yes" bante hain -- live me isse
    # bahut kam nikle to iska matlab distribution shift hai (Phase 2 me guard).
    expected_yes_rate = float((oof >= decision_threshold).mean()) if oof is not None else None

    y_pred = (y_proba >= decision_threshold).astype(int)

    accuracy = accuracy_score(y_test, y_pred)
    precision = precision_score(y_test, y_pred, zero_division=0)   # convert-class: Yes bole to kitne sahi
    recall = recall_score(y_test, y_pred, zero_division=0)         # convert-class: kitne actual converts pakde
    f1 = f1_score(y_test, y_pred, zero_division=0)
    cm = confusion_matrix(y_test, y_pred)
    try:
        auc = roc_auc_score(y_test, y_proba)
    except Exception:
        auc = float("nan")

    # --- Build the human-readable test comparison table ---
    test_predictions_df = df.loc[X_test.index, [
        "counsellor_name", "recording_link", "student_persona", "core_resistance"
    ]].copy()
    test_predictions_df["actual_outcome"] = y_test.map({1: "Converted (Yes)", 0: "Not Converted"})
    test_predictions_df["predicted_outcome"] = pd.Series(y_pred, index=X_test.index).map(
        {1: "Converted (Yes)", 0: "Not Converted"}
    )
    test_predictions_df["predicted_probability"] = pd.Series(y_proba, index=X_test.index).round(3)
    test_predictions_df["correct_prediction"] = (
        test_predictions_df["actual_outcome"] == test_predictions_df["predicted_outcome"]
    )
    test_predictions_df = test_predictions_df.sort_values("predicted_probability", ascending=False)

    # --- HONEST BASELINE COMPARISON (yeh pehle report me hi nahi tha) ---
    # Imbalanced data pe "sabko No bol do" wala dumb baseline bhi high accuracy
    # deta hai. Asli sawaal: model USSE behtar hai ya nahi. Purane report me
    # sirf 85% accuracy likha aata tha aur kisi ko pata nahi chalta tha ki
    # always-No se 75% aata hai -- aur live me to model 49% pe tha, yaani
    # baseline se BADTAR. Ab ye teen number hamesha saath dikhenge.
    test_base_rate = float(y_test.mean()) if len(y_test) else 0.0
    baseline_accuracy = 1.0 - test_base_rate      # sabko "No" bolne pe
    precision_lift = (precision / test_base_rate) if test_base_rate > 0 else 0.0

    metrics = {
        "trained": True,
        "accuracy": round(accuracy, 3),
        "precision": round(precision, 3),
        "recall": round(recall, 3),
        "f1_score": round(f1, 3),
        "decision_threshold": round(decision_threshold, 3),
        "threshold_note": threshold_note,
        "expected_yes_rate": (round(expected_yes_rate, 3)
                              if expected_yes_rate is not None else None),
        "recall_convert": round(recall, 3),
        "precision_convert": round(precision, 3),
        "roc_auc": round(auc, 3) if auc == auc else "n/a",
        "split_kind": split_kind,
        "test_base_rate": round(test_base_rate, 3),
        "baseline_accuracy_always_no": round(baseline_accuracy, 3),
        "precision_lift_vs_baseline": round(precision_lift, 2),
        "predicted_convert_in_test": int(y_pred.sum()),
        "actual_convert_in_test": int(y_test.sum()),
        "confusion_matrix": cm.tolist(),
        "train_size": len(X_train),
        "test_size": len(X_test),
        "features_used": feature_numeric + feature_categorical,
        # --- HEALTH GATE ---
        # Purana gate: accuracy >= 82% YA auc >= 0.75. Dono leaky features ki
        # wajah se aaram se pass ho jaate the, jabki live model bekaar tha.
        # Naya gate seedha poochta hai: model "always No" se behtar hai?
        #   - AUC se: converts ko alag pehchaan paata hai?
        #   - precision lift se: "Yes" bolne ka koi matlab hai?
        "meets_threshold": (auc == auc and auc >= MIN_AUC
                            and precision_lift >= MIN_PRECISION_LIFT),
    }

    # feature importances -- calibrated wrapper ke andar se nikaalna padta hai
    try:
        inner = model
        if isinstance(model, CalibratedClassifierCV):
            inner = model.calibrated_classifiers_[0].estimator
        cat_names = list(
            inner.named_steps["preprocess"].named_transformers_["cat"]
            .get_feature_names_out(feature_categorical))
        metrics["feature_importances"] = dict(zip(
            feature_numeric + cat_names,
            inner.named_steps["classifier"].feature_importances_.round(4).tolist()))
    except Exception as e:
        log.warning(f"Feature importances nahi nikal paaye: {e}")
        metrics["feature_importances"] = {}

    # --- REFIT ON ALL DATA ---
    # Every number above (accuracy, AUC, threshold) comes from a model that was
    # kept away from the newest 20 percent of calls: that is what makes the test
    # honest. The model that SCORES live leads should not throw that data away,
    # so once the test is done it is trained again on every labelled call.
    # Same settings, same threshold; only the amount of data changes.
    metrics["scoring_model_trained_on"] = len(X_train)
    try:
        full_model = clone(model)
        full_model.fit(X, y)
        model = full_model
        metrics["scoring_model_trained_on"] = len(X)
        log.info(f"Scoring model refit on all {len(X)} labelled calls "
                 f"(the test above used {len(X_train)}).")
    except Exception as e:
        log.warning(f"Refit on all data failed ({e}); scoring with the test-split model.")

    log.info(f"Model trained | Accuracy: {accuracy:.1%} (always-No baseline: "
             f"{baseline_accuracy:.1%}) | Precision: {precision:.1%} "
             f"(base rate {test_base_rate:.1%}, lift {precision_lift:.2f}x) | "
             f"Recall: {recall:.1%} | AUC: {metrics['roc_auc']}")
    log.info(f"Confusion Matrix:\n{cm}")
    log.info(f"Test predictions: {test_predictions_df['correct_prediction'].sum()}/{len(test_predictions_df)} correct")
    if not metrics["meets_threshold"]:
        log.warning("MODEL HEALTH: kamzor -- 'Yes' pe zyada bharosa mat karo, "
                    "priority ranking use karo. (Report tab me detail hai.)")

    return model, metrics, test_predictions_df


# ==============================================================================
# ANALYZING PENDING CALLS (independent of intelligence_engine.py, but
# similar Drive + Gemini logic - just no conversion_tag since it's unknown)
# ==============================================================================

import io
import random
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from google.cloud import storage
from google.api_core.exceptions import NotFound as GCSNotFound

GCS_BUCKET_NAME = "counsellor-call-audio-staging"  # same bucket intelligence_engine.py uses
INLINE_UPLOAD_THRESHOLD_MB = 18.0
MAX_RETRIES = 2          # timeout badhne ke baad zyada retry ki zaroorat nahi (time bachao)
BASE_BACKOFF_SECONDS = 5


def init_drive_and_gcs(creds):
    drive_service = build("drive", "v3", credentials=creds)
    gcs_client = storage.Client(project=creds.project_id, credentials=creds)
    try:
        bucket = gcs_client.get_bucket(GCS_BUCKET_NAME)
    except GCSNotFound:
        bucket = gcs_client.create_bucket(GCS_BUCKET_NAME, project=creds.project_id, location=GEMINI_LOCATION)
    return drive_service, bucket


def save_created_time(file_id, created):
    """Remember a recording's Drive date so it is fetched only once."""
    try:
        conn = sqlite3.connect(STATE_DB_PATH)
        conn.execute("UPDATE file_status SET created_time = ? WHERE file_id = ?",
                     (created.isoformat(), file_id))
        conn.commit()
        conn.close()
    except Exception as e:
        log.warning(f"Could not save created_time for {file_id}: {e}")


def get_file_created_date(drive_service, file_id):
    """Drive se file ki asli createdTime (recording date) laata hai -- ek sasta
    metadata call. Isse days_since_call accurate hota hai (updated_at proxy nahi).
    Fail par None."""
    try:
        meta = drive_service.files().get(fileId=file_id, fields="createdTime").execute()
        ct = meta.get("createdTime")  # e.g. "2026-06-20T10:30:00.000Z"
        if ct:
            return datetime.fromisoformat(ct.replace("Z", "+00:00"))
    except Exception as e:
        log.warning(f"createdTime fetch fail for {file_id}: {e}")
    return None


def download_drive_file(drive_service, file_id, max_retries=MAX_RETRIES):
    for attempt in range(max_retries):
        try:
            request = drive_service.files().get_media(fileId=file_id)
            fh = io.BytesIO()
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while not done:
                _, done = downloader.next_chunk()
            return fh.getvalue()
        except Exception as e:
            # Non-audio / Google Docs type file -> turant skip, retry se time waste na ho
            if "fileNotDownloadable" in str(e) or "Only files with binary content" in str(e):
                raise RuntimeError(f"Not a downloadable audio file (skipped): {e}")
            if attempt < max_retries - 1:
                time.sleep(BASE_BACKOFF_SECONDS * (attempt + 1))
            else:
                raise RuntimeError(f"Drive download failed: {e}")


def resolve_mime_type(file_name):
    lower = file_name.lower().strip()
    if lower.endswith(".wav"):
        return "audio/wav"
    if lower.endswith((".m4a", ".mp4")):
        return "audio/mp4"
    if lower.endswith(".aac"):
        return "audio/aac"
    if lower.endswith(".ogg"):
        return "audio/ogg"
    return "audio/mp3"


def build_audio_part(bucket, audio_bytes, mime_type, file_name):
    size_mb = len(audio_bytes) / (1024 * 1024)
    if size_mb <= INLINE_UPLOAD_THRESHOLD_MB:
        return types.Part.from_bytes(data=audio_bytes, mime_type=mime_type), (lambda: None)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", file_name)
    blob_path = f"prediction_staging/{int(time.time())}_{random.randint(1000,9999)}_{safe_name}"
    blob = bucket.blob(blob_path)
    blob.upload_from_string(audio_bytes, content_type=mime_type)
    gcs_uri = f"gs://{bucket.name}/{blob_path}"
    return types.Part.from_uri(file_uri=gcs_uri, mime_type=mime_type), (lambda: blob.delete())


def analyze_pending_call_for_scores(ai_client, bucket, audio_bytes, mime_type, file_name,
                                    counsellor_name, journey_context=""):
    """Yeh intelligence_engine.py ke analyze function se MILTA-JULTA hai,
    lekin yahan conversion_tag NAHI diya jaata (kyunki pata hi nahi hai) -
    sirf objective call-quality scores aur persona/resistance nikalte hain,
    jo prediction model ke features banenge.

    journey_context: agar is SAME student (phone) se pehle bhi baat hui hai, to
    un calls ka short summary -- taaki AI poori journey dekh ke is latest call
    ko samjhe (pehli call mein undecided tha par ab commit kar diya, waghera)."""

    usage_log.set_context(counsellor_name, file_name)
    context_block = ""
    if journey_context:
        context_block = f"""
IMPORTANT -- this SAME student (same phone number) has spoken to us before.
Earlier calls, oldest first:
{journey_context}
Judge the latest call in the light of this whole journey.
"""

    prompt = f"""
You are an elite Sales Quality Auditor for an educational institution.
Listen carefully to this sales call between counsellor '{counsellor_name}' and a
prospective student, and really understand what happened -- the student's real
situation, what they wanted, and what is holding them back. We do NOT yet know
if this lead converted; assess the call on its own merit and use your own deep
judgment (these fields are guidance, not rigid rules -- think, don't answer
mechanically).

{OFFLINE_ONLY_RULE}
{context_block}

ACCURACY RULE: every statement must come from what was actually said on this
call. Do not invent names, fees, dates, offers or promises. If the call is too
short or unclear to judge something, say so in that field instead of guessing.

Then give practical, human coaching in simple, clear English (no Hindi or
Hinglish, no jargon): why this lead might NOT convert, and exactly what the
counsellor should say or do on the next follow-up to win them.

Return ONLY valid JSON, no markdown, starting with {{ and ending with }}:
{{
  "call_description": "A clear 3-5 sentence plain-language summary of what ACTUALLY happened on this call: the student's situation, what they wanted, the main things discussed, how the counsellor responded (did they ask about the student first, recommend one batch, fix a day and time for the next step, answer the student's concerns), and how the call ended. Write it so anyone reading later understands the call without hearing it.",
  "student_persona": "Background of the student (e.g. Working Professional, Final Year Student, Parent inquiring)",
  "core_resistance": "Primary objection raised (e.g. High Fee, Time Conflict, Comparing Competitors)",
  "objection_handling_score": 7.5,
  "closing_skill_score": 7.0,
  "overall_pitch_score": 7.2,
  "why_not_convert": "In simple language, the main reason(s) this lead may NOT convert (the real friction). If it looks likely to convert, say what is working in its favour.",
  "what_to_say_next": "2-3 short, simple English lines the counsellor should say or do on the next follow-up to convert THIS specific lead, based on the actual conversation."
}}
"""
    last_error = None
    for attempt in range(MAX_RETRIES):
        cleanup = lambda: None
        try:
            audio_part, cleanup = build_audio_part(bucket, audio_bytes, mime_type, file_name)
            response = call_with_deadline(lambda: ai_client.models.generate_content(
                model=GEMINI_MODEL,
                contents=[audio_part, prompt],
                config=types.GenerateContentConfig(labels={"app": "counsellors-ai"},response_mime_type="application/json", temperature=0.2,
                                                   thinking_config=audio_thinking_config(types))
            ))
            cleanup()
            if response and response.text:
                text = response.text.strip()
                text = re.sub(r"^```(json)?", "", text).strip()
                text = re.sub(r"```$", "", text).strip()
                return json.loads(text)
        except AICallTimeout as e:
            last_error = e
            cleanup()
            break  # stuck once -> skip now, try again on the next run
        except Exception as e:
            last_error = e
            cleanup()
            time.sleep(BASE_BACKOFF_SECONDS * (attempt + 1))

    log.warning(f"Could not analyze pending call {file_name}: {last_error}")
    return None


# ==============================================================================
# TIME-BASED FOLLOW-UP RECOMMENDATION
# ==============================================================================
# Combine karte hain: predicted probability + call kitne din purani hai.
# Logic: high probability + old call = urgent follow-up. Low probability +
# very old call = low priority. Medium probability = specific day-count
# follow-up suggest karo.

def describe_key_signals(signals):
    """Sheet ke liye ek chhoti line: is call me model ne kya-kya DEKHA.

    Isse prediction "black box" nahi rehti -- counsellor padh ke samajh sakta
    hai ki "Yes/No" kis basis pe aaya, aur agar galat lage to Remarks me bata
    sakta hai. Jo cheezein conversion badhati hain unpe [+], ghatati hain unpe
    [-] lagta hai."""
    if not signals:
        return "-"
    good, bad = [], []
    for k in cs.SIGNAL_KEYS:
        if signals.get(k) is not True:
            continue
        label = cs.SIGNAL_LABELS.get(k, k)
        (bad if k in NEGATIVE_SIGNALS else good).append(label)
    parts = []
    intent = signals.get("student_intent")
    if intent and intent != "Unknown":
        parts.append(f"Intent: {intent}")
    stage = signals.get("call_stage")
    if stage and stage != "Other":
        parts.append(f"Stage: {stage}")
    if good:
        parts.append("[+] " + ", ".join(good[:4]))
    if bad:
        parts.append("[-] " + ", ".join(bad[:4]))
    return " | ".join(parts) if parts else "No clear signal in the call summary"


# Wo signals jo (asli data me) conversion GHATATE hain -- sirf display ke liye.
NEGATIVE_SIGNALS = {
    "objection_left_unaddressed", "family_approval_pending", "one_way_feature_dump",
    "schedule_conflict", "distance_or_stay_issue",
}


def followup_action(priority, days_since_call, days_left):
    """Plain-English instruction for the counsellor (no percentages)."""
    if priority == "High":
        if days_since_call >= 7:
            return "Call today. This student showed real interest and time is running out."
        return "Call within the next 2 days while interest is fresh."
    if priority == "Medium":
        return f"Follow up within {max(1, min(3, days_left))} days and fix a clear next step."
    if days_left <= 3:
        return "Lower priority. One last follow-up before the 15-day window closes."
    return "Lower priority. Follow up after the High and Medium leads."


# ==============================================================================
# SHEET OUTPUT
# ==============================================================================

MODEL_REPORT_HEADERS = ["Measure", "Value"]

TEST_PREDICTIONS_TAB_NAME = "Model_Test_Predictions"
TEST_PREDICTIONS_HEADERS = [
    "counsellor_name", "recording_link", "student_persona", "core_resistance",
    "actual_outcome", "predicted_outcome", "predicted_probability", "correct_prediction"
]

# What counsellors see: only what they need to act on a lead. Model details
# (probabilities, accuracy) live in Sheet 2, not here.
PREDICTIONS_HEADERS = [
    "Counsellor Name", "File Name", "Recording Link", "Call Date",
    "Days Left To Convert", "Follow-Up Priority", "What To Do",
    "Main Objection", "Why It May Not Convert", "What To Say Next", "Remarks",
]

# "remarks" ek fix column hai jisme manually type kiya jata hai. Sheet daily
# clear+rebuild hoti hai isliye khud column persist nahi hota -- overwrite se
# theek pehle jo bhi is column mein bhara tha use date + counsellor + recording
# ke saath neeche wali history tab mein save kar dete hain, phir naya khali
# "remarks" column banta hai.
PREDICTIONS_REMARKS_HISTORY_TAB = "Conversion_Predictions_Remarks_History"
PREDICTIONS_REMARKS_HISTORY_HEADERS = ["date", "counsellor_name", "recording_link", "remarks"]


def write_test_predictions(dashboard_ss, test_predictions_df):
    """Har test-set call ka ACTUAL vs PREDICTED outcome side-by-side likhta
    hai - taaki manually verify kiya ja sake ki model genuinely sahi predict
    kar raha hai, sirf accuracy % par bharosa karne ke bajaye. Galat
    predictions bhi yahan dikhengi (correct_prediction = False), taaki pata
    chale model kaha confuse ho raha hai."""
    ws = ensure_tab_exists(dashboard_ss, TEST_PREDICTIONS_TAB_NAME, TEST_PREDICTIONS_HEADERS)
    ws.clear()
    ws.append_row(TEST_PREDICTIONS_HEADERS)

    rows = test_predictions_df[TEST_PREDICTIONS_HEADERS].values.tolist()
    if rows:
        ws.append_rows(rows)

    correct_count = test_predictions_df["correct_prediction"].sum()
    total_count = len(test_predictions_df)
    log.info(f"Test predictions table written: {correct_count}/{total_count} correct "
             f"({correct_count/total_count:.1%}) - see '{TEST_PREDICTIONS_TAB_NAME}' tab.")


def write_model_report(dashboard_ss, metrics):
    """Plain-English model report. The first block answers the only question
    that matters: do the predictions work on real calls?"""
    ws = ensure_tab_exists(dashboard_ss, MODEL_REPORT_TAB_NAME, MODEL_REPORT_HEADERS)
    ws.clear()
    rows = [MODEL_REPORT_HEADERS,
            ["Report updated", datetime.now().strftime("%Y-%m-%d %H:%M")]]
    if not metrics.get("trained"):
        rows.append(["Model trained", "No -- " + str(metrics.get("reason", "-"))])
        ws.update(range_name="A1", values=rows)
        return

    def real_block(title, rw):
        if not rw:
            return [[title, "No predictions have a real result yet."]]
        auc = rw.get("rw_auc")
        verdict = ("Better than guessing" if rw["rw_precision_lift"] >= MIN_PRECISION_LIFT
                   else "No better than guessing")
        return [
            [title, verdict],
            ["  Predictions with a real result", rw["rw_resolved"]],
            ["  Correct predictions (per 100)", rw["rw_accuracy"]],
            ["  Correct if we said 'No' to everyone (per 100)", rw["rw_baseline_always_no"]],
            ["  When it said 'will join', how many joined (per 100)", rw["rw_precision"]],
            ["  How many join anyway (per 100 calls)", rw["rw_base_rate"]],
            ["  Ranking quality (0.5 = coin toss, 1.0 = perfect)", auc if auc is not None else "-"],
        ]

    rows += [[""] * 2]
    rows += real_block("REAL RESULTS, all past predictions", metrics.get("real_world") or real_world_metrics())
    rows += real_block("REAL RESULTS, since the learning-loop fix",
                       metrics.get("real_world_since_fix") or real_world_metrics(True))
    rows += [
        ["Model in use", "Trained on real live results" if metrics.get("model_kind") == "live"
         else "Trained on analysed Master calls (live-results model starts automatically "
              f"after {LIVE_MODEL_MIN_ROWS} real results)"],
        ["Good enough to promise Yes/No?", ("Yes" if metrics.get("reliable") else
                                     "No -- counsellors only see Follow-Up Priority until real results prove it works")
         + f" (basis: {metrics.get('reliability_basis', '-')})"],
        [""] * 2,
        ["TEST ON HELD-OUT CALLS (newest 20 percent)", metrics.get("split_kind", "-")],
        ["  Correct predictions (per 100)", round(100 * metrics["accuracy"], 1)],
        ["  Correct if we said 'No' to everyone (per 100)",
         round(100 * metrics.get("baseline_accuracy_always_no", 0), 1)],
        ["  When it said 'will join', how many joined (per 100)",
         round(100 * metrics["precision_convert"], 1)],
        ["  Of those who joined, how many it caught (per 100)", round(100 * metrics["recall_convert"], 1)],
        ["  Ranking quality (0.5 = coin toss, 1.0 = perfect)", metrics.get("roc_auc", "-")],
        ["  Training calls / test calls", f"{metrics['train_size']} / {metrics['test_size']}"],
        ["Model that scores live leads", f"Trained again on all {metrics.get('scoring_model_trained_on', '-')} "
                                         "labelled calls after this test, so no data is wasted"],
        ["Note", "Test numbers are measured on old calls. Trust the REAL RESULTS block above."],
    ]
    dropped = metrics.get("dropped_features") or []
    if dropped:
        rows.append(["Features removed (behave differently on live calls)", ", ".join(dropped)])
    rows.append([""] * 2)
    rows.append(["WHAT THE MODEL LOOKS AT MOST", ""])
    for feature, importance in sorted(metrics.get("feature_importances", {}).items(),
                                      key=lambda x: x[1], reverse=True)[:15]:
        rows.append([_pretty_feature_name(feature), importance])
    ws.resize(rows=max(len(rows), 2), cols=2)
    ws.update(range_name="A1", values=[[_cell(a), _cell(b)] for a, b in rows])
    log.info(f"Model report written to '{MODEL_REPORT_TAB_NAME}'.")


def prediction_sheet_row(c, scores_data, days_left, priority, recommendation,
                         objection_label=None):
    """One Conversion_Predictions row, in PREDICTIONS_HEADERS order (Remarks
    is added empty when the tab is written). Main Objection shows the short
    category (e.g. "Fee concern") when one is known, not the long AI text.
    Days left is blank when the call date is unknown, never a guess."""
    label = objection_label if objection_label and objection_label != "Uncategorized" \
        else c["resistance_raw"]
    return [
        c["counsellor_name"], c["file_name"], c["rec_link"], c["call_date_str"],
        days_left if c["call_date_str"] not in ("", "-") else "", priority, recommendation,
        label,
        scores_data.get("why_not_convert", "-"),
        scores_data.get("what_to_say_next", "-"),
    ]


def write_predictions(dashboard_ss, prediction_rows):
    ws = ensure_tab_exists(dashboard_ss, PREDICTIONS_TAB_NAME, PREDICTIONS_HEADERS)
    archive_remarks_before_overwrite(
        dashboard_ss, ws, id_cols=["Counsellor Name", "Recording Link"], remarks_col="Remarks",
        history_tab=PREDICTIONS_REMARKS_HISTORY_TAB, history_headers=PREDICTIONS_REMARKS_HISTORY_HEADERS,
    )
    ws.clear()
    ws.append_row(PREDICTIONS_HEADERS)
    if prediction_rows:
        # har cell ko safe scalar banao (Gemini kabhi list de de to crash na ho)
        safe_rows = [[_cell(v) for v in row] + [""] for row in prediction_rows]  # + naya khali "remarks"
        ws.append_rows(safe_rows)
    try:  # sorting from the header filter always moves whole rows
        ws.freeze(rows=1)
        ws.set_basic_filter()
    except Exception as e:
        log.warning(f"Could not add the filter on '{PREDICTIONS_TAB_NAME}': {e}")
    log.info(f"{len(prediction_rows)} predictions written to '{PREDICTIONS_TAB_NAME}' tab.")


# ==============================================================================
# CONVERSION INSIGHTS  (patterns nikaal kar coaching-friendly bana dete hain)
# ==============================================================================
# Yeh tab poora DERIVED hai (labeled training data se). Kisi existing tab ko
# chhuata nahi -- sirf padhta hai aur ek naye read-only tab mein easy-language
# insights daalta hai: kaunsa student-type convert hota hai, kaunsi objection
# deals maarti hai, achhi vs kharab call ke scores kya hote hain, aur model
# sabse zyada kis cheez ko dekh kar decide karta hai. Yeh overall aur week-wise
# dashboards ko "samajhne" ke liye extra layer hai.

INSIGHTS_TAB_NAME = "Conversion_Insights"
INSIGHTS_HEADERS = ["insight", "number", "iska matlab (easy language)"]


def _pretty_feature_name(feat):
    """Model ke feature naam ko aam-boli mein badal deta hai."""
    mapping = {
        "objection_handling_score": "Objection handling score",
        "closing_skill_score": "Closing skill score",
        "overall_pitch_score": "Overall pitch quality",
        "counsellor_historical_rate": "Counsellor's past conversion record",
        "num_touchpoints": "Number of calls with this student",
        "touchpoint_index": "Which call with this student it was",
    }
    if feat in mapping:
        return mapping[feat]
    if feat.startswith("persona_bucket_"):
        return "Student type: " + feat[len("persona_bucket_"):]
    if feat.startswith("resistance_bucket_"):
        return "Objection type: " + feat[len("resistance_bucket_"):]
    # blind behavioural signals (call_signals.py)
    pretty = cs.pretty_signal(feat)
    return pretty if pretty != feat else feat


def summarize_win_loss_themes(ai_client, texts, kind_desc):
    """Free-text notes (winning strikes ya drop-offs) ko Gemini se 4-6 common
    easy-language themes mein summarize karta hai. Defensive: fail hone par []
    return karta hai taaki poora insights build na ruke."""
    clean = [str(t).strip() for t in texts
             if str(t).strip() and str(t).strip() != "-" and "None" not in str(t)]
    if not clean:
        return []
    sample = clean[:200]  # prompt ko chhota rakhne ke liye cap
    joined = "\n".join(f"- {t}" for t in sample)
    prompt = f"""
Below are notes from {len(sample)} sales calls describing {kind_desc}.

{joined}

Find the 4-6 most COMMON themes across these notes. For each theme write ONE
short line in SIMPLE everyday language (Hinglish is fine, NO sales jargon) that
a counsellor or HR person instantly understands.

Return ONLY a valid JSON array of strings, e.g. ["theme line 1", "theme line 2"].
No markdown, no extra text.
"""
    try:
        response = ai_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=[prompt],
            config=types.GenerateContentConfig(labels={"app": "counsellors-ai"},response_mime_type="application/json", temperature=0.3)
        )
        text = response.text.strip()
        text = re.sub(r"^```(json)?", "", text).strip()
        text = re.sub(r"```$", "", text).strip()
        themes = json.loads(text)
        return [str(t).strip() for t in themes if str(t).strip()][:6]
    except Exception as e:
        log.warning(f"Could not summarize themes ({kind_desc}): {e}")
        return []


def build_insights_rows(ai_client, training_table, metrics):
    """training_table (buckets + target ke saath) se easy-language insight rows
    banata hai. Zyada tar pandas aggregation; aakhir ke do sections (kya kaam
    karta hai / kya deal maarta hai) ke liye Gemini se theme-summary."""
    df = training_table
    rows = []
    total = len(df)
    overall_rate = df["target"].mean() if total else 0.0
    overall_pct = overall_rate * 100

    rows.append(["=== OVERALL PICTURE ===", "", ""])
    rows.append(["Total analyzed calls (labeled)", total,
                 "Itni calls par ye saare insights bane hain"])
    rows.append(["Overall conversion rate", f"{overall_pct:.1f}%",
                 f"Har 100 calls mein lagbhag {round(overall_pct)} convert hoti hain"])

    # --- COUNSELLOR-WISE: har counsellor ka apna performance (best -> worst) ---
    rows.append(["", "", ""])
    rows.append(["=== COUNSELLOR-WISE PERFORMANCE (best se worst) ===", "", ""])
    # NOTE: pehle yahan "avg pitch" dikhta tha (overall_pitch_score ka average).
    # Woh score us AI ne diya tha jise call ka result pehle se pata tha, isliye
    # wo skill ka maap nahi -- result ka echo tha, aur usse counsellor ko judge
    # karna galat tha. Uski jagah ab ek ASLI aadat ka number: kitni calls me
    # pitch se pehle student ki zaroorat samjhi gayi (poore data me sabse bada
    # conversion lever, ~+40 pts).
    agg = {"calls": ("target", "count"), "conv": ("target", "mean")}
    has_disc = "sig_needs_discovery_done" in df.columns
    if has_disc:
        agg["disc"] = ("sig_needs_discovery_done", "mean")
    cw = df.groupby("counsellor_name").agg(**agg).sort_values("conv", ascending=False)
    team_disc = float(df["sig_needs_discovery_done"].mean()) if has_disc else None
    for name, r in cw.iterrows():
        rate = r["conv"] * 100
        cnt = int(r["calls"])
        sub = df[df["counsellor_name"] == name]["resistance_bucket"].mode()
        top_obj = str(sub.iloc[0]) if len(sub) else "-"
        if rate >= overall_pct:
            meaning = f"Overall se upar. Sabse zyada aane wali objection: {top_obj}"
        else:
            meaning = f"Overall se neeche -- dhyan chahiye. Sabse zyada objection: {top_obj}"
        extra = ""
        if has_disc and team_disc is not None:
            extra = (f" | zaroorat pehle samjhi: {100*r['disc']:.0f}% calls "
                     f"(team {100*team_disc:.0f}%)")
        rows.append([str(name), f"{rate:.0f}% convert ({cnt} calls){extra}", meaning])

    # --- Persona: kaunsa student-type sabse zyada convert hota hai ---
    rows.append(["", "", ""])
    rows.append(["=== KAUNSA STUDENT-TYPE SABSE ZYADA CONVERT HOTA HAI ===", "", ""])
    persona = (df.groupby("persona_bucket")["target"]
                 .agg(["mean", "count"]).sort_values("mean", ascending=False))
    for bucket, r in persona.iterrows():
        rate = r["mean"] * 100
        cnt = int(r["count"])
        if rate >= overall_pct:
            meaning = "Achhi conversion -- aise leads ko priority do, jaldi follow-up"
        else:
            meaning = "Conversion kam -- aise leads pe extra mehnat/alag pitch chahiye"
        rows.append([str(bucket), f"{rate:.0f}% convert  ({cnt} calls)", meaning])

    # --- Resistance: kaunsi objection sabse zyada deal maarti hai (worst first) ---
    rows.append(["", "", ""])
    rows.append(["=== KAUNSI OBJECTION SABSE ZYADA DEAL MAARTI HAI ===", "", ""])
    resist = (df.groupby("resistance_bucket")["target"]
                .agg(["mean", "count"]).sort_values("mean", ascending=True))
    for bucket, r in resist.iterrows():
        rate = r["mean"] * 100
        cnt = int(r["count"])
        if rate < overall_pct:
            meaning = "Yahan conversion sabse kam -- is objection ki handling training zaroori"
        else:
            meaning = "Yeh objection aane par bhi conversion theek rehti hai"
        rows.append([str(bucket), f"{rate:.0f}% convert  ({cnt} calls)", meaning])

    # --- SABSE KAAM KI CHEEZ: kaunsi AADAT kitna conversion badalti hai ---
    # Yeh section poori sheet ka sabse actionable hissa hai: har blind
    # behavioural signal ke liye "ye hua" vs "ye nahi hua" ka ASLI conversion
    # farak. Counsellor isse seedha jaan sakta hai ki kal kya badalna hai.
    sig_cols = [c for c in df.columns if c.startswith("sig_")]
    if sig_cols and "signals_known" in df.columns:
        sdf = df[df["signals_known"] == 1.0]
        if len(sdf) >= 100:
            impacts = []
            for c in sig_cols:
                with_ = sdf[sdf[c] == 1.0]
                without = sdf[sdf[c] == 0.0]
                if len(with_) < 30 or len(without) < 30:
                    continue
                a, b = with_["target"].mean(), without["target"].mean()
                impacts.append((a - b, c, a, b, len(with_), len(without)))
            impacts.sort(key=lambda x: -abs(x[0]))
            if impacts:
                rows.append(["", "", ""])
                rows.append(["=== KAUNSI AADAT CONVERSION BADALTI HAI "
                             "(asli data se -- yahi kal se follow karo) ===", "", ""])
                rows.append(["Signal", "Hua -> convert%  |  Nahi hua -> convert%",
                             "Farak (pts) aur iska matlab"])
                for gap, c, a, b, n1, n0 in impacts:
                    label = _pretty_feature_name(c)
                    key = c[4:]
                    if abs(gap) < 0.03:
                        meaning = "Koi khaas farak nahi -- ispe zor dene ki zaroorat nahi"
                    elif gap > 0:
                        meaning = (f"{100*gap:+.0f} pts -- JITNA ZYADA KARO UTNA ACHHA."
                                   + (" Ye counsellor ke haath me hai."
                                      if key in cs.COUNSELLOR_CONTROLLABLE else
                                      " (Ye student ki taraf ka factor hai -- ise "
                                      "pehchaan kar pitch badlo, blame nahi.)"))
                    else:
                        meaning = (f"{100*gap:+.0f} pts -- ISSE BACHO."
                                   + (" Ye counsellor ke haath me hai."
                                      if key in cs.COUNSELLOR_CONTROLLABLE else
                                      " (Ye student ki taraf ka factor hai -- "
                                      "counsellor ki galti nahi; strategy badlo.)"))
                    rows.append([label,
                                 f"Hua ({n1} calls): {100*a:.0f}%  |  "
                                 f"Nahi hua ({n0} calls): {100*b:.0f}%",
                                 meaning])

    # --- Student ka intent aur call ka stage ---
    for col, title in [("student_intent", "STUDENT KA INTENT LEVEL"),
                       ("call_stage", "CALL KA STAGE")]:
        if col in df.columns and df[col].nunique() > 1:
            rows.append(["", "", ""])
            rows.append([f"=== {title} vs CONVERSION ===", "", ""])
            g = df.groupby(col)["target"].agg(["mean", "count"]).sort_values("mean", ascending=False)
            for val, r in g.iterrows():
                if int(r["count"]) < 20:
                    continue
                rows.append([str(val), f"{100*r['mean']:.0f}% convert ({int(r['count'])} calls)",
                             "Isse lead priority tay karo"])

    # --- Purane AI scores: model se HATA diye gaye, wajah saaf likhi hai ---
    rows.append(["", "", ""])
    rows.append(["=== PURANE AI PITCH-SCORES: MODEL SE KYUN HATAYE GAYE ===", "", ""])
    for col, label in [("objection_handling_score", "Objection handling"),
                       ("closing_skill_score", "Closing skill"),
                       ("overall_pitch_score", "Overall pitch")]:
        if col not in df.columns:
            continue
        conv = df[df["target"] == 1][col].mean()
        noconv = df[df["target"] == 0][col].mean()
        if pd.notna(conv) and pd.notna(noconv):
            gap = conv - noconv
            rows.append([f"{label} (avg score)",
                         f"Convert hui: {conv:.1f}  |  Nahi hui: {noconv:.1f}",
                         f"Farak ~{gap:.1f} pts dikhta hai, par ye score us AI ne diya "
                         f"tha jise call ka RESULT pehle se bata diya gaya tha -- "
                         f"isliye ye 'skill ka maap' nahi, result ka echo hai. "
                         f"Model ab ispe train NAHI hota (padhne ke liye rakha hai)."])

    # --- Model kya sabse zyada dekh kar decide karta hai ---
    if metrics.get("trained") and metrics.get("feature_importances"):
        rows.append(["", "", ""])
        rows.append(["=== MODEL SABSE ZYADA KYA DEKH KE DECIDE KARTA HAI ===", "", ""])
        top = sorted(metrics["feature_importances"].items(),
                     key=lambda x: x[1], reverse=True)[:8]
        for feat, imp in top:
            rows.append([_pretty_feature_name(feat), imp,
                         "Jitna bada number, model utna zyada is cheez ko dekhta hai"])

    # --- KYA KAAM KARTA HAI: jeeti hui calls ke winning strikes se ---
    if "counsellor_winning_strike" in df.columns:
        wins = df[df["target"] == 1]["counsellor_winning_strike"].dropna().tolist()
        win_themes = summarize_win_loss_themes(
            ai_client, wins,
            "what the counsellor did well that WON the student over (successful calls)")
        if win_themes:
            rows.append(["", "", ""])
            rows.append(["=== KYA KAAM KARTA HAI (jeeti hui calls se) ===", "", ""])
            for t in win_themes:
                rows.append(["Winning move", t, "Isko aur calls mein dohrao"])

    # --- KYA DEAL MAARTA HAI: haari hui calls ke drop-offs se ---
    if "the_drop_off_leakage" in df.columns:
        losses = df[df["target"] == 0]["the_drop_off_leakage"].dropna().tolist()
        loss_themes = summarize_win_loss_themes(
            ai_client, losses,
            "the moment or reason the lead was LOST (failed calls)")
        if loss_themes:
            rows.append(["", "", ""])
            rows.append(["=== KYA DEAL MAARTA HAI (haari hui calls se) ===", "", ""])
            for t in loss_themes:
                rows.append(["Deal-killer", t, "Isse bachne ki training do"])

    return rows


def write_insights(dashboard_ss, insights_rows):
    ws = ensure_tab_exists(dashboard_ss, INSIGHTS_TAB_NAME, INSIGHTS_HEADERS)
    ws.clear()
    ws.append_row(INSIGHTS_HEADERS)
    if insights_rows:
        ws.append_rows(insights_rows)
    log.info(f"Conversion insights written to '{INSIGHTS_TAB_NAME}' tab "
             f"({len(insights_rows)} rows).")


# ==============================================================================
# MAIN
# ==============================================================================

def main():
    import sys
    run_phase_2 = "--predict-pending" in sys.argv

    start_time = time.time()
    log.info("=" * 70)
    log.info("CONVERSION PREDICTOR RUN STARTED")
    if run_phase_2:
        log.info("Mode: TRAIN + VALIDATE + PREDICT PENDING CALLS")
    else:
        log.info("Mode: TRAIN + VALIDATE ONLY (pending-call predictions skipped)")
        log.info("Run with '--predict-pending' flag once you've confirmed accuracy is good.")
    log.info("=" * 70)

    creds = service_account.Credentials.from_service_account_file(CREDENTIALS_JSON_PATH, scopes=SCOPES)
    g_client, ai_client = init_services()
    dashboard_ss = g_client.open_by_key(DASHBOARD_SPREADSHEET_ID)
    source_ss = g_client.open_by_key(SOURCE_SPREADSHEET_ID)  # Sheet 1 -- ab predictions yahan jaati hain

    # --- PHASE 1: Train & validate model on existing labeled data ---
    log.info("Phase 1: Loading labeled training data...")
    labeled_df = load_labeled_data(g_client)

    if labeled_df.empty:
        log.warning("No labeled data found in Master_Call_Intelligence. Cannot train model.")
        return

    log.info(f"Loaded {len(labeled_df)} labeled calls for training.")

    # --- LEARNING LOOP: close out any past predictions whose real outcome is
    # now known (call crossed the 15-day buffer and got a real label). This
    # runs every time, even in train-only mode. ---
    log.info("Resolving past predictions against newly-known outcomes...")
    newly_resolved, tracking_rows = resolve_predictions(labeled_df)
    log.info(f"  {newly_resolved} prediction(s) newly resolved this run.")
    write_prediction_tracking(dashboard_ss, tracking_rows)

    training_table, persona_map, resistance_map = build_training_table(ai_client, labeled_df)

    log.info("Training and evaluating model...")
    model, metrics, test_predictions_df = train_and_evaluate_model(
        training_table, FEATURE_NUMERIC, FEATURE_CATEGORICAL)
    # Live (production) performance bhi report me -- pehle ye sirf
    # Prediction_Tracking me ek raw accuracy tha, isliye ye baat kisi ko dikhti
    # nahi thi ki live model baseline se BADTAR chal raha hai.
    if metrics.get("trained"):
        metrics["real_world"] = real_world_metrics()
        rw = metrics["real_world"]
        if rw:
            log.info(f"LIVE performance (purani resolved predictions): "
                     f"accuracy {rw['rw_accuracy']}% vs always-No baseline "
                     f"{rw['rw_baseline_always_no']}% | 'Yes' precision "
                     f"{rw['rw_precision']}% vs base rate {rw['rw_base_rate']}% "
                     f"(lift {rw['rw_precision_lift']}x)")
    write_model_report(dashboard_ss, metrics)

    if not metrics.get("trained"):
        log.warning("=" * 70)
        log.warning("Model could NOT be trained.")
        log.warning(f"Details: {metrics.get('reason', 'See Model_Accuracy_Report tab for metrics.')}")
        log.warning("=" * 70)
        return

    write_test_predictions(dashboard_ss, test_predictions_df)

    # --- INSIGHTS: labeled data se coaching-friendly patterns (naya tab) ---
    # Conversion_Insights tab retired: Counsellor_Overview now carries the
    # coaching (in plain English), and this tab cost extra AI calls.
    if BUILD_INSIGHTS_TAB:
        log.info("Building conversion insights (patterns for coaching)...")
        try:
            insights_rows = build_insights_rows(ai_client, training_table, metrics)
            write_insights(dashboard_ss, insights_rows)
        except Exception as e:
            log.warning(f"Could not build insights tab: {e}")

    log.info("=" * 70)
    log.info(f"VALIDATION COMPLETE | Accuracy: {metrics['accuracy']:.1%} | "
             f"Precision: {metrics['precision']:.1%} | Recall: {metrics['recall']:.1%}")
    log.info(f"Check the '{TEST_PREDICTIONS_TAB_NAME}' tab to manually verify predicted vs actual outcomes.")
    log.info(f"Check the '{MODEL_REPORT_TAB_NAME}' tab for full metrics.")
    log.info("=" * 70)

    if not metrics.get("meets_threshold"):
        log.warning(f"MODEL HEALTH = KAMZOR: AUC {metrics.get('roc_auc')} (chahiye >= {MIN_AUC}) "
                    f"aur 'Yes' ka precision lift {metrics.get('precision_lift_vs_baseline')}x "
                    f"(chahiye >= {MIN_PRECISION_LIFT}x). Matlab model abhi 'sabko No bol do' se "
                    f"saaf behtar nahi hai -- Yes/No pe poora bharosa mat karo, Priority ranking "
                    f"se leads chuno. Model_Accuracy_Report tab me poori wajah likhi hai.")

    if not run_phase_2:
        elapsed = time.time() - start_time
        log.info(f"Run complete in {elapsed/60:.1f} min. Re-run with '--predict-pending' "
                 f"to also analyze and predict on the pending (15-day buffer) calls.")
        return

    # NOTE: pehle yahan model kamzor hone par predictions BAND ho jaati thi
    # (return). Us se daily dashboard khaali reh jaata -- aur asli dikkat ye thi
    # ki purana gate leaky features ki wajah se hamesha PASS ho jaata tha, to
    # usne kabhi kuch roka bhi nahi. Ab predictions banti hain (counsellors ko
    # roz leads chahiye) par model_health saaf likha jaata hai, taaki kamzor
    # model pe koi andha bharosa na kare.
    if not metrics.get("meets_threshold"):
        log.warning("Model is weak on held-out calls; only the Follow-Up Priority "
                    "ranking is shown to counsellors.")

    log.info(f"Proceeding to Phase 2 (--predict-pending flag was set)...")

    # --- PHASE 2: Analyze pending (SKIPPED_RECENT) calls and predict ---
    log.info("Phase 2: Loading pending calls (15-day buffer, unknown outcome)...")
    pending_df = load_pending_calls_from_state_db()

    if pending_df.empty:
        log.info("No pending calls found to predict on. Done.")
        write_predictions(source_ss, [])
        elapsed = time.time() - start_time
        log.info(f"CONVERSION PREDICTOR RUN COMPLETE in {elapsed/60:.1f} min")
        return

    log.info(f"Found {len(pending_df)} pending calls to analyze and predict.")
    # Tuned decision threshold (0.5 nahi) -- yahi se Yes/No + tier decide hoga.
    threshold = metrics.get("decision_threshold", 0.5)
    log.info(f"Using tuned decision threshold = {threshold:.2f} for Yes/No.")
    drive_service, bucket = init_drive_and_gcs(creds)

    pending_cache = _load_json_cache(PENDING_ANALYSIS_CACHE_PATH)
    if pending_cache.get("_v") != PENDING_CACHE_VERSION:
        # prompt/model badla hai -> purani cache stale, fresh se shuru
        pending_cache = {"_v": PENDING_CACHE_VERSION}
    reused = 0

    # --- JOURNEY MAPS: same phone ki purani calls (Master analyzed + pending) ---
    # Isse har pending call ko uski POORI student-journey ke saath predict karte
    # hain: pehli call mein pata na chala ho par follow-up mein signal aa gaya ho.
    master_by_phone = defaultdict(list)
    if "student_phone" in labeled_df.columns:
        for _, mr in labeled_df.iterrows():
            ph = clean_phone(mr.get("student_phone", ""))
            if not ph:
                continue
            master_by_phone[ph].append({
                "date": str(mr.get("call_date", "-")),
                "tag": str(mr.get("conversion_tag", "-")),
                "desc": str(mr.get("call_description", "") or mr.get("core_resistance", "-"))[:400],
            })
    pending_phone_map = {}                 # file_id -> phone
    pending_by_phone = defaultdict(list)   # phone -> [file_id]
    for _, pr in pending_df.iterrows():
        ph = extract_phone_from_filename(pr["file_name"])
        pending_phone_map[str(pr["file_id"])] = ph
        if ph:
            pending_by_phone[ph].append(str(pr["file_id"]))
    multi_touch = sum(1 for p, ids in pending_by_phone.items()
                      if len(ids) + len(master_by_phone.get(p, [])) >= 2)
    log.info(f"Journey maps ready: {multi_touch} pending calls are follow-ups "
             f"(same number pe pehle bhi baat hui) -- inhe poori journey ke saath predict karenge.")

    # ============ PASS 1: saari pending calls ANALYZE karo (cache/analyze) ============
    # Analysis (audio->scores) aur prediction ko alag kar diya, taaki beech mein ek
    # baar naye persona/resistance texts ko EXISTING buckets me map kar sakein
    # (train/serve skew fix) -- warna "Uncategorized" ho ke model base-rate (No) pe
    # gir jaata tha aur live predictions dab jaati thi.
    analyzed_calls = []
    unseen_personas, unseen_resistances = set(), set()
    for seq, (_, row) in enumerate(pending_df.iterrows(), start=1):
        file_id = str(row["file_id"])
        file_name = row["file_name"]
        counsellor_name = row["counsellor_name"]
        rec_link = row["rec_link"]

        # --- is call ki student-journey context + touchpoints count ---
        phone = pending_phone_map.get(file_id)
        ctx_parts = []
        for c in master_by_phone.get(phone, [])[:5]:   # pehle ki analyzed calls
            ctx_parts.append(f"[{c['date']} · {c['tag']}] {c['desc']}")
        for other_fid in pending_by_phone.get(phone, []):  # pehle analyze ho chuki pending calls
            if other_fid == file_id:
                continue
            od = pending_cache.get(other_fid)
            if isinstance(od, dict) and od.get("call_description"):
                ctx_parts.append(f"[earlier pending call] {str(od.get('call_description'))[:400]}")
        journey_context = "\n".join(f"- {p}" for p in ctx_parts)
        num_touchpoints = float(len(master_by_phone.get(phone, [])) +
                                len(pending_by_phone.get(phone, []))) or 1.0

        # Model ko AS-OF index chahiye (yeh is student se kaunsi baar ki baat
        # thi), total count nahi -- training me feature aisa hi bana hai. Agar
        # yahan total bhej dein to ek hi journey ki teeno calls ko "3" mil jaata
        # hai, jabki training me unhe 1, 2, 3 mila tha -> chhota train/serve
        # mismatch. Display ke liye total (touch_int) alag rakha hai.
        pend_list = pending_by_phone.get(phone, [])
        pos = pend_list.index(file_id) if file_id in pend_list else 0
        touchpoint_index = float(len(master_by_phone.get(phone, [])) + pos + 1)

        touch_int = int(num_touchpoints)
        if touch_int > 1:
            prior_dates = [c["date"] for c in master_by_phone.get(phone, [])
                           if c.get("date") and c["date"] != "-"]
            first_txt = f", first on {min(prior_dates)}" if prior_dates else ""
            journey_note = (f"Follow-up: we have spoken to this number {touch_int} times"
                            f"{first_txt}. Advice is based on the whole journey.")
        else:
            journey_note = "First call with this student."

        try:
            def _analyze_now(file_id=file_id, file_name=file_name,
                             counsellor_name=counsellor_name, journey_context=journey_context):
                audio = download_drive_file(drive_service, file_id)
                return analyze_pending_call_for_scores(
                    ai_client, bucket, audio, resolve_mime_type(file_name), file_name,
                    counsellor_name, journey_context)

            scores_data, analysis_source = analyze_or_reuse(
                is_known_recording=True,
                cached_analysis=pending_cache.get(file_id),
                analyzer=_analyze_now,
                allow_known=ANALYZE_PENDING_CALLS,
            )
            if analysis_source == "deferred":
                log.warning(
                    f"  [{seq}/{len(pending_df)}] Deferring previously-seen pending "
                    f"recording {file_name}: still within the 15-day ERP buffer and no "
                    "saved predictor analysis; Gemini will not be called."
                )
                continue
            if analysis_source == "reused":
                reused += 1
                log.info(f"  [{seq}/{len(pending_df)}] {file_name} -- cached analysis reuse.")
            elif analysis_source == "analyzed":
                if not scores_data:
                    continue
                pending_cache[file_id] = scores_data
                _save_json_cache(PENDING_ANALYSIS_CACHE_PATH, pending_cache)
                log.info(f"  [{seq}/{len(pending_df)}] {file_name} -- NEW call analysed with Gemini.")

            # Days since call - ASLI recording date Drive se (createdTime), taaki
            # "kab call karo" ka urgency sahi ho. Fetch fail ho to updated_at fallback.
            created = pd.to_datetime(row.get("created_time"), errors="coerce", utc=True)
            if pd.isna(created):
                created = get_file_created_date(drive_service, file_id)
                if created is not None:
                    save_created_time(file_id, created)
            else:
                created = created.to_pydatetime()
            if created is not None:
                now = datetime.now(created.tzinfo) if created.tzinfo else datetime.now()
                days_since_call = max(0, (now - created).days)
                call_date_str = created.strftime("%Y-%m-%d")
            else:
                call_date_str = "-"
                try:
                    first_seen = datetime.fromisoformat(row["updated_at"])
                    days_since_call = (datetime.now() - first_seen).days
                except Exception:
                    days_since_call = 0

            # Counsellor ka rate training jaisi hi smoothing se (labeled data se),
            # taaki train aur serve ka matlab ek jaisa rahe.
            counsellor_rate = counsellor_rate_for_serving(labeled_df, counsellor_name)

            persona_raw = scores_data.get("student_persona", "Unknown")
            resistance_raw = scores_data.get("core_resistance", "Unknown")
            if persona_raw not in persona_map:
                unseen_personas.add(persona_raw)
            if resistance_raw not in resistance_map:
                unseen_resistances.add(resistance_raw)

            analyzed_calls.append({
                "file_name": file_name, "counsellor_name": counsellor_name, "rec_link": rec_link,
                "call_date_str": call_date_str, "days_since_call": days_since_call,
                "num_touchpoints": num_touchpoints, "touchpoint_index": touchpoint_index,
                "touch_int": touch_int, "journey_note": journey_note,
                "counsellor_rate": counsellor_rate,
                "persona_raw": persona_raw, "resistance_raw": resistance_raw,
                "scores_data": scores_data,
            })
        except Exception as e:
            log.error(f"  Failed to analyze pending call {file_name}: {e}")
            continue

    _save_json_cache(PENDING_ANALYSIS_CACHE_PATH, pending_cache)

    # ============ SKEW FIX: naye persona/resistance ko EXISTING buckets me map ============
    # (Uncategorized ki jagah -- isse live probabilities training jaisi ho jaati hain.)
    known_persona_buckets = [b for b in sorted(set(persona_map.values())) if b != "Uncategorized"]
    known_resistance_buckets = [b for b in sorted(set(resistance_map.values())) if b != "Uncategorized"]
    serve_persona = map_unseen_to_known(
        ai_client, list(unseen_personas), known_persona_buckets,
        "persona_bucket", "the student's background/persona on a sales call")
    serve_resistance = map_unseen_to_known(
        ai_client, list(unseen_resistances), known_resistance_buckets,
        "resistance_bucket", "the primary objection/resistance raised by the student")
    full_persona = {**persona_map, **serve_persona}
    full_resistance = {**resistance_map, **serve_resistance}
    log.info(f"Skew fix: {len(serve_persona)}/{len(unseen_personas)} unseen personas + "
             f"{len(serve_resistance)}/{len(unseen_resistances)} unseen resistances "
             f"existing buckets me map ho gaye (Uncategorized nahi).")

    # ============ BLIND SIGNALS (pending calls ke liye) ============
    # Bilkul WAHI pipeline jo training pe chali thi -- same prompt, same masking,
    # same cache. Isi wajah se train/serve skew structurally nahi ho sakta.
    log.info("Pending calls ke blind behavioural signals nikaal rahe hain...")
    serve_texts = {i: c["scores_data"].get("call_description", "")
                   for i, c in enumerate(analyzed_calls)}
    try:
        serve_sig = cs.extract_signals(ai_client, serve_texts)
    except Exception as e:
        log.warning(f"Pending signals nikal nahi paaye: {e}")
        serve_sig = {}
    for i, c in enumerate(analyzed_calls):
        c["signals"] = serve_sig.get(i) or {}
        c["signal_row"] = cs.signals_to_row(c["signals"])

    # ============ SKEW AUDIT + RETRAIN ============
    # Ab hamare paas training features AUR live features dono hain, to compare
    # kar sakte hain. Jo feature live me training jaisa behave na kare use
    # hataate hain, aur model ko BACHE HUE features pe DOBARA train karte hain
    # (training sasti hai -- kuch second). Isse model kabhi aise feature pe
    # bharosa nahi karega jo live me maujood/matlabdaar nahi hai.
    serve_frame = pd.DataFrame([{
        "counsellor_historical_rate": c["counsellor_rate"],
        "touchpoint_index": c["touchpoint_index"],
        "persona_bucket": full_persona.get(c["persona_raw"], "Uncategorized"),
        "resistance_bucket": full_resistance.get(c["resistance_raw"], "Uncategorized"),
        **c["signal_row"],
    } for c in analyzed_calls])

    kept_numeric, kept_categorical, audit_rows = audit_feature_skew(
        training_table, serve_frame, FEATURE_NUMERIC, FEATURE_CATEGORICAL)
    dropped = [f for f in FEATURE_NUMERIC + FEATURE_CATEGORICAL
               if f not in kept_numeric + kept_categorical]

    if dropped:
        log.info("Bache hue features pe model dobara train kar rahe hain...")
        model2, metrics2, test_pred2 = train_and_evaluate_model(
            training_table, kept_numeric, kept_categorical)
        if metrics2.get("trained"):
            model, metrics, test_predictions_df = model2, metrics2, test_pred2
            threshold = metrics.get("decision_threshold", threshold)
            metrics["real_world"] = real_world_metrics()
            log.info(f"Retrain ke baad: AUC {metrics.get('roc_auc')}, "
                     f"precision lift {metrics.get('precision_lift_vs_baseline')}x, "
                     f"threshold {threshold:.2f}")
        else:
            log.warning("Retrain fail hua -- purana model hi use kar rahe hain.")
            kept_numeric, kept_categorical = FEATURE_NUMERIC, FEATURE_CATEGORICAL
            dropped = []

    metrics["skew_audit"] = audit_rows
    metrics["dropped_features"] = [
        _pretty_feature_name(f) for f in dropped]

    # ============ LEARNING LOOP: model trained on real live results ============
    # Every prediction stores the features the model saw. Once enough of those
    # calls have a real result, train on THEM -- same blind analysis as the
    # calls we predict today, so there is no train/live mismatch.
    model_kind = "master"
    live_table = load_live_training_table()
    if (len(live_table) >= LIVE_MODEL_MIN_ROWS
            and int(live_table["target"].sum()) >= LIVE_MODEL_MIN_CONVERTS):
        live_num = [f for f in FEATURE_NUMERIC if f in live_table.columns]
        live_cat = [f for f in FEATURE_CATEGORICAL if f in live_table.columns]
        for f in live_num:
            live_table[f] = pd.to_numeric(live_table[f], errors="coerce").fillna(0.0)
        for f in live_cat:
            live_table[f] = live_table[f].fillna("Unknown").astype(str)
        m3, met3, tp3 = train_and_evaluate_model(live_table, live_num, live_cat)
        if m3 is not None and met3.get("trained") and met3.get("meets_threshold"):
            model, metrics, test_predictions_df = m3, met3, tp3
            kept_numeric, kept_categorical = live_num, live_cat
            model_kind = "live"
            log.info(f"Using model trained on {len(live_table)} real live results "
                     f"(AUC {met3.get('roc_auc')}).")
        else:
            log.info("Live-results model not better than guessing yet -- keeping the main model.")
    else:
        log.info(f"Live-results model needs {LIVE_MODEL_MIN_ROWS} resolved predictions with "
                 f"stored features (have {len(live_table)}); it starts automatically.")
    metrics["model_kind"] = model_kind

    # ============ PASS 2: score every analysed pending call ============
    feature_cols = kept_numeric + kept_categorical
    full_rows, all_rows = [], []
    for c in analyzed_calls:
        row = {
            "counsellor_historical_rate": c["counsellor_rate"],
            "touchpoint_index": c["touchpoint_index"],
            "persona_bucket": full_persona.get(c["persona_raw"], "Uncategorized"),
            "resistance_bucket": full_resistance.get(c["resistance_raw"], "Uncategorized"),
            **c["signal_row"],
        }
        full_rows.append(row)
        all_rows.append({k: row.get(k) for k in feature_cols})
    serve_X = pd.DataFrame(all_rows, columns=feature_cols)
    all_probs = model.predict_proba(serve_X)[:, 1] if len(serve_X) else []

    # --- Is the model good enough to say "likely to join"? ---
    rw_new = real_world_metrics(only_with_features=True)
    metrics["real_world_since_fix"] = rw_new
    if rw_new and rw_new.get("rw_resolved", 0) >= RELIABLE_MIN_RESOLVED:
        reliable = rw_new.get("rw_precision_lift", 0) >= MIN_PRECISION_LIFT
        metrics["reliability_basis"] = f"{rw_new['rw_resolved']} real results since the fix"
    else:
        reliable = model_kind == "live" and bool(metrics.get("meets_threshold"))
        metrics["reliability_basis"] = ("test on real live results" if model_kind == "live"
                                        else "not enough real results yet")
    metrics["reliable"] = reliable
    serve_threshold = metrics.get("decision_threshold", 0.5)
    log.info(f"Model reliable enough to show 'Likely To Join': {reliable} "
             f"({metrics['reliability_basis']})")

    # Follow-up priority by RANK among today's pending calls (robust even when
    # the absolute probabilities are off): top 20% High, next 30% Medium.
    order = sorted(range(len(analyzed_calls)), key=lambda k: -float(all_probs[k]))
    n_calls = len(order)
    priority_of = {}
    for rank, k in enumerate(order):
        frac = rank / max(n_calls, 1)
        priority_of[k] = "High" if frac < 0.20 else ("Medium" if frac < 0.50 else "Low")

    prediction_rows = []
    for i, c in enumerate(analyzed_calls):
        try:
            scores_data = c["scores_data"]
            probability = float(all_probs[i])
            priority = priority_of[i]
            days = int(c["days_since_call"])
            days_left = max(0, MATURITY_DAYS - days)
            recommendation = followup_action(priority, days, days_left)
            predicted_outcome = ("Converted (Yes)" if probability >= serve_threshold
                                 else "Not Converted")
            record_prediction(
                c["rec_link"], c["counsellor_name"], c["file_name"], probability,
                predicted_outcome, datetime.now().strftime("%Y-%m-%d %H:%M"),
                features=full_rows[i], model_kind=model_kind,
            )
            prediction_rows.append((probability, prediction_sheet_row(
                c, scores_data, days_left, priority, recommendation,
                objection_label=full_resistance.get(c["resistance_raw"]))))
        except Exception as e:
            log.error(f"  Failed to predict for {c.get('file_name')}: {e}")
            continue

    # cache save + prune (keep only calls that are still pending)
    current_ids = set(pending_df["file_id"].astype(str))
    pending_cache = {k: v for k, v in pending_cache.items() if k in current_ids}
    pending_cache["_v"] = PENDING_CACHE_VERSION
    _save_json_cache(PENDING_ANALYSIS_CACHE_PATH, pending_cache)
    log.info(f"Pending-analysis cache: {reused} reused, "
             f"{len(analyzed_calls) - reused} newly analysed.")

    try:
        write_model_report(dashboard_ss, metrics)
        write_test_predictions(dashboard_ss, test_predictions_df)
    except Exception as e:
        log.warning(f"Could not rewrite the model report: {e}")

    prediction_rows.sort(key=lambda rp: rp[0], reverse=True)
    final_rows = [rp[1] for rp in prediction_rows]
    write_predictions(source_ss, final_rows)

    elapsed = time.time() - start_time
    log.info("=" * 70)
    log.info(f"CONVERSION PREDICTOR RUN COMPLETE in {elapsed/60:.1f} min | "
             f"{len(final_rows)} predictions generated (Conversion_Predictions in Sheet 1)")
    log.info(f"Predictions sheet: {source_ss.url}")
    log.info("=" * 70)


if __name__ == "__main__":
    # Crash hone par pura traceback LOG FILE mein jaana chahiye. Pehle woh
    # sirf console pe jaata tha, aur run_all.py child ka output capture nahi
    # karta -- isliye log mein bas "Services initialized" ke baad sannata
    # dikhta tha aur wajah pata hi nahi chalti thi.
    try:
        main()
    except Exception:
        log.exception("CONVERSION PREDICTOR RUN FAILED (unhandled error)")
        raise
