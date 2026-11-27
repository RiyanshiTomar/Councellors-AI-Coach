"""
================================================================================
 COUNSELLOR CALL INTELLIGENCE ENGINE  (v2 - Production Hardened)
================================================================================
Kya naya hai is version mein (purane code se):

1. Large audio handling fixed -> Vertex AI ka Gemini direct file-upload API
   support nahi karta (woh sirf Gemini Developer/API-key wale mode mein
   chalta hai). Isliye: chote files (<18MB) seedha inline jaati hain (fast),
   aur bade files temporarily Google Cloud Storage (GCS) mein stage hoke
   wahan se Gemini ko bheji jaati hain - na ki blind truncate kiya jaata hai
   jaisa purane code mein ho raha tha. Staged files turant delete ho jaati
   hain analysis ke baad (aur bhool jaaye to bhi 1-din ka auto-cleanup hai).
2. SQLite local state DB (`pipeline_state.db`) -> crash-safe resume.
   Agar script kabhi beech mein ruk jaaye (laptop band, internet gaya, quota
   khatam), dobara chalane par sirf wahi files process hongi jo abhi tak
   'COMPLETED' nahi hui. Already done files dobara se kabhi nahi chalengi.
3. Exponential backoff + jitter on retries -> fixed sleep(45) ki jagah smart
   retry, jisse total runtime kaafi kam ho jaata hai.
4. File-based logging (`pipeline.log`) -> raat ko cron se chalao, subah log
   file kholke pura summary dekh lo (kitni files process hui, kitni fail
   hui, kis counsellor ki kitni recordings aayi).
5. Batched sheet writes per-counsellor (not per-file) -> Google Sheets API
   pe bahut kam load, rate-limit errors kam.
6. Dashboard tab auto-build -> counsellor-wise aggregated performance metrics,
   har run ke baad refresh hoti hai. AB INCLUDES "trainable_action" column -
   ek-line simple action jo batata hai kis cheez par counsellor ko train
   karna hai (ai_coaching_insight se alag - woh paragraph hai, yeh seedha
   one-line training instruction hai).
7. Designed for daily cron -> idempotent. Har din chalao, sirf naye files
   process hongi, purani skip ho jaayengi.

ONE-TIME SETUP NEEDED:
- Service account ko 'Storage Admin' ya kam se kam 'Storage Object Admin' +
  bucket-create permission chahiye, taaki yeh script khud GCS staging bucket
  bana sake (GCS_BUCKET_NAME variable mein naam set hai). Agar tum khud ek
  bucket bana ke uska naam GCS_BUCKET_NAME mein daal do, to yeh permission
  ki bhi zaroorat nahi padegi.

Setup ek baar karna hai, fir yeh roz khud chal sakta hai (cron ke saath).
================================================================================
"""

import project_config as _cfg
import os
import io
import re
import sys
import json
import time
import random
import logging
import sqlite3
from datetime import datetime, timedelta
from contextlib import contextmanager

import pandas as pd
import gspread

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from google import genai
from google.genai import types
from google.cloud import storage
from google.api_core.exceptions import NotFound as GCSNotFound

from pipeline_idempotence import (
    NEW_UPLOAD_CUTOFF,
    PENDING_CACHE_VERSION,
    analyze_or_reuse,
    analysis_from_pending_cache,
    completed_row_from_json,
    created_after_cutoff,
    find_master_row,
    index_master_rows,
    recording_analysis_action,
    recording_conversion_tag,
    recording_identity_keys,
    sheet_row_values,
)
from sheet_safety import write_master_rows_safely
from counsellor_names import canonical_name
from ai_limits import call_with_deadline, AICallTimeout, AUDIO_HTTP_TIMEOUT_MS, audio_thinking_config
import usage_log

# ==============================================================================
# CONFIGURATION  (sab settings yahin se control karo)
# ==============================================================================

CREDENTIALS_JSON_PATH = _cfg.CREDENTIALS_JSON_PATH  # set in project_config.py
MAIN_FOLDER_ID = _cfg.MAIN_FOLDER_ID  # set in project_config.py
ERP_SPREADSHEET_URL = _cfg.ERP_SPREADSHEET_URL  # set in project_config.py
TARGET_SPREADSHEET_ID = _cfg.SOURCE_SPREADSHEET_ID  # set in project_config.py

TARGET_TAB_NAME = "Master_Call_Intelligence"
CACHE_TAB_NAME = "Counsellor_Memory_Ledger"
DASHBOARD_TAB_NAME = "Performance_Dashboard"

AGING_THRESHOLD_DAYS = 15

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DB_PATH = os.path.join(SCRIPT_DIR, "pipeline_state.db")
LOG_FILE_PATH = os.path.join(SCRIPT_DIR, "pipeline.log")

GEMINI_MODEL = _cfg.GEMINI_MODEL  # set in project_config.py
                                          # analysis reliably and is ~5-10x cheaper
                                          # than pro. Pro reserved only when a future
                                          # need genuinely requires deeper reasoning.
MAX_RETRIES = 2                          # cost guard: 403 PERMISSION_DENIED is non-
                                          # retryable (billing/quota), so a long retry
                                          # chain just burns money. One retry is enough
                                          # for transient flakes.
BASE_BACKOFF_SECONDS = 6
MAX_BACKOFF_SECONDS = 60
FILE_API_POLL_INTERVAL = 4
FILE_API_POLL_TIMEOUT = 300

GCS_BUCKET_NAME = "counsellor-call-audio-staging"
GCS_STAGING_PREFIX = "call_audio_temp"
INLINE_UPLOAD_THRESHOLD_MB = 18.0

SHEET_WRITE_BATCH_SIZE = 25

# ==============================================================================
# LOGGING SETUP
# ==============================================================================

def setup_logging():
    logger = logging.getLogger("intelligence_engine")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%Y-%m-%d %H:%M:%S")

    file_handler = logging.FileHandler(LOG_FILE_PATH, encoding="utf-8")
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(fmt)
    logger.addHandler(console_handler)

    return logger

log = setup_logging()


# ==============================================================================
# LOCAL STATE DATABASE
# ==============================================================================

@contextmanager
def get_db():
    conn = sqlite3.connect(STATE_DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_state_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS file_status (
                file_id TEXT PRIMARY KEY,
                file_name TEXT,
                phone_number TEXT,
                counsellor_name TEXT,
                rec_link TEXT,
                status TEXT DEFAULT 'PENDING',
                attempts INTEGER DEFAULT 0,
                last_error TEXT,
                ai_data_json TEXT,
                row_meta_json TEXT,
                updated_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pipeline_config (
                config_key TEXT PRIMARY KEY,
                config_value TEXT NOT NULL
            )
        """)
        conn.execute(
            "INSERT OR IGNORE INTO pipeline_config (config_key, config_value) "
            "VALUES ('new_upload_cutoff', ?)",
            (NEW_UPLOAD_CUTOFF,),
        )
        existing_cols = [row[1] for row in conn.execute("PRAGMA table_info(file_status)").fetchall()]
        if "phone_number" not in existing_cols:
            conn.execute("ALTER TABLE file_status ADD COLUMN phone_number TEXT")
        if "created_time" not in existing_cols:
            # Drive createdTime of the recording -- lets the predictor know which
            # calls are still inside the 15-day window without asking Drive again.
            conn.execute("ALTER TABLE file_status ADD COLUMN created_time TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_status ON file_status(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_counsellor ON file_status(counsellor_name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_phone ON file_status(phone_number)")
    log.info(f"State DB ready at {STATE_DB_PATH}")


def get_new_upload_cutoff():
    with get_db() as conn:
        row = conn.execute(
            "SELECT config_value FROM pipeline_config WHERE config_key = 'new_upload_cutoff'"
        ).fetchone()
    if not row:
        raise RuntimeError("Durable new-upload cutoff is missing from pipeline_config.")
    return row[0]


def get_file_state(file_id):
    with get_db() as conn:
        cur = conn.execute("SELECT * FROM file_status WHERE file_id = ?", (file_id,))
        row = cur.fetchone()
        if not row:
            return None
        cols = [c[0] for c in cur.description]
        return dict(zip(cols, row))


def normalize_phone_number(phone):
    """Phone ko 10-digit normalized key mein convert karta hai, taaki follow-up
    detection same student ko accurately match kar sake."""
    if phone is None:
        return None
    digits = re.sub(r'\D', '', str(phone).strip())
    if len(digits) >= 10:
        return digits[-10:]
    return None


def has_prior_phone_touch(phone):
    """Ek hi student ke follow-up calls ko 15-day skip se bahar rakhta hai.
    Filename-only detection se bahar, state DB ke stored phone_number aur
    previous row_meta_json ke phone field ko bhi scan karta hai.

    Indexed phone_number column use karta hai (purana full-table scan O(N) ka
    tha -- har call pe 14k rows scan karta tha, pipeline ko ghanton slow kar
    deta tha). Ab phone_number exact match index se O(log N) mein hota hai;
    sirf legacy rows jinka phone_number abhi tak NULL hai, unke liye
    file_name fallback chalti hai (sirf first few hundred rows -- legacy data)."""
    normalized_phone = normalize_phone_number(phone)
    if not normalized_phone:
        return False

    with get_db() as conn:
        # 1. Direct indexed lookup on stored phone_number column (fast)
        hit = conn.execute(
            "SELECT 1 FROM file_status WHERE phone_number = ? LIMIT 1",
            (normalized_phone,),
        ).fetchone()
        if hit:
            return True

        # 2. Legacy fallback: phone_number NULL hai but file_name mein number hai.
        #    Yeh sirf purane rows ke liye hai jo migration se pehle insert hue.
        #    Phone-number NULL files (legacy) ko LIMIT 500 tak hi scan karte hain
        #    taaki pipeline slow na ho. Agar legacy mein yeh phone pehli baar aa
        #    raha hai to 500 mein nahi milega -- acceptable trade-off, kyonki nayi
        #    files already phone_number column populate karti hain.
        legacy_rows = conn.execute(
            "SELECT file_name FROM file_status WHERE phone_number IS NULL LIMIT 500"
        ).fetchall()
        for (file_name,) in legacy_rows:
            if extract_phone_from_filename(file_name) == normalized_phone:
                return True

    return False


def upsert_file_state(file_id, **fields):
    fields["updated_at"] = datetime.now().isoformat()
    with get_db() as conn:
        existing = conn.execute("SELECT file_id FROM file_status WHERE file_id = ?", (file_id,)).fetchone()
        if existing:
            set_clause = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(f"UPDATE file_status SET {set_clause} WHERE file_id = ?",
                         (*fields.values(), file_id))
        else:
            fields["file_id"] = file_id
            cols = ", ".join(fields.keys())
            placeholders = ", ".join("?" for _ in fields)
            conn.execute(f"INSERT INTO file_status ({cols}) VALUES ({placeholders})", tuple(fields.values()))


def get_pending_or_failed_for_retry(max_attempts=MAX_RETRIES):
    with get_db() as conn:
        cur = conn.execute("""
            SELECT file_id FROM file_status
            WHERE status NOT IN ('COMPLETED', 'SKIPPED_RECENT')
            AND attempts < ?
        """, (max_attempts,))
        return {r[0] for r in cur.fetchall()}


def get_completed_file_states():
    with get_db() as conn:
        cur = conn.execute("SELECT * FROM file_status WHERE status = 'COMPLETED'")
        cols = [c[0] for c in cur.description]
        return {
            row[0]: dict(zip(cols, row))
            for row in cur.fetchall()
        }


def get_all_rows_for_sheet_sync(counsellor_name=None):
    with get_db() as conn:
        if counsellor_name:
            cur = conn.execute(
                "SELECT file_id, row_meta_json FROM file_status WHERE status='COMPLETED' AND counsellor_name=?",
                (counsellor_name,))
        else:
            cur = conn.execute("SELECT file_id, row_meta_json FROM file_status WHERE status='COMPLETED'")
        return cur.fetchall()


# ==============================================================================
# PERSISTED ANALYSIS CACHE  (file_id -> ai_data JSON)
# ==============================================================================
# Reuses a completed analysis if SQLite or the Master-sheet write was interrupted.
# Pending calls use conversion_predictor's versioned cache until the ERP buffer ends.
INRUN_ANALYSIS_CACHE_PATH = os.path.join(SCRIPT_DIR, "_inrun_analysis_cache.json")
PENDING_ANALYSIS_CACHE_PATH = os.path.join(SCRIPT_DIR, "pending_analysis_cache.json")


def _load_inrun_cache():
    if os.path.exists(INRUN_ANALYSIS_CACHE_PATH):
        try:
            with open(INRUN_ANALYSIS_CACHE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def _save_inrun_cache(data):
    try:
        with open(INRUN_ANALYSIS_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception as e:
        log.warning(f"Could not save in-run analysis cache: {e}")


def get_cached_analysis(file_id):
    """Return the persisted full analysis for this Drive file ID, if present."""
    cache = _load_inrun_cache()
    entry = cache.get(file_id)
    if isinstance(entry, dict) and entry.get("ai_data"):
        return entry["ai_data"]
    return None


def cache_analysis(file_id, ai_data):
    cache = _load_inrun_cache()
    cache[file_id] = {"ai_data": ai_data, "ts": datetime.now().isoformat()}
    _save_inrun_cache(cache)


# ==============================================================================
# ENTERPRISE SERVICE INIT
# ==============================================================================

def init_enterprise_services():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/cloud-platform"
    ]
    creds = service_account.Credentials.from_service_account_file(CREDENTIALS_JSON_PATH, scopes=scopes)
    g_client = gspread.authorize(creds)
    drive_service = build('drive', 'v3', credentials=creds)

    ai_client = genai.Client(
        vertexai=True,
        project=creds.project_id,
        location=_cfg.GEMINI_LOCATION,
        credentials=creds,
        http_options=types.HttpOptions(timeout=AUDIO_HTTP_TIMEOUT_MS),  # milliseconds
    )
    usage_log.instrument(ai_client, "intelligence_engine")

    gcs_client = storage.Client(project=creds.project_id, credentials=creds)
    gcs_bucket = ensure_gcs_bucket(gcs_client, creds.project_id)

    log.info("Enterprise services initialized (Sheets, Drive, Vertex AI, GCS).")
    return g_client, drive_service, ai_client, gcs_bucket


def ensure_gcs_bucket(gcs_client, project_id):
    try:
        bucket = gcs_client.get_bucket(GCS_BUCKET_NAME)
        log.info(f"GCS staging bucket found: gs://{GCS_BUCKET_NAME}")
        return bucket
    except GCSNotFound:
        log.info(f"GCS bucket '{GCS_BUCKET_NAME}' not found. Attempting to create it...")
        try:
            bucket = gcs_client.create_bucket(GCS_BUCKET_NAME, project=project_id, location="us-central1")
            bucket.add_lifecycle_delete_rule(age=1)
            bucket.patch()
            log.info(f"GCS bucket created: gs://{GCS_BUCKET_NAME} (auto-expires objects after 1 day)")
            return bucket
        except Exception as e:
            raise RuntimeError(
                f"Could not find or create GCS bucket '{GCS_BUCKET_NAME}'. "
                f"Please create it manually in your GCP project (Cloud Storage > Create Bucket) "
                f"or grant the service account 'Storage Admin' role. Original error: {e}"
            )


# ==============================================================================
# LIVE ERP ENROLLMENT SCANNER
# ==============================================================================

def build_erp_sync_cache(g_client):
    log.info("Syncing conversion database from organization ERP...")
    try:
        erp_sheet = g_client.open_by_url(ERP_SPREADSHEET_URL).worksheet("ERP_Admission")
        df_erp = pd.DataFrame(erp_sheet.get_all_records())
    except Exception as e:
        log.error(f"ERP sync connection dropped: {e}")
        return {}

    df_erp.columns = [str(col).strip().lower() for col in df_erp.columns]
    phone_col, date_col, name_col = None, None, None
    for col in df_erp.columns:
        if "primary" in col or "mobile" in col or "phone" in col:
            phone_col = col
        if "joining" in col or "join" in col:
            date_col = col
        if "parent" in col or "student" in col or "candidate" in col:
            name_col = col

    if not phone_col:
        phone_col = df_erp.columns[-1]

    match_map = {}
    for _, row in df_erp.iterrows():
        raw_phone = str(row.get(phone_col, '')).strip()
        clean_phone = re.sub(r'\D', '', raw_phone)[-10:]
        if len(clean_phone) == 10:
            student_raw_name = str(row.get(name_col, 'Verified Student')).strip() if name_col else "Verified Student"
            clean_name = student_raw_name.split("  ")[0] if student_raw_name else "Verified Student"
            match_map[clean_phone] = {
                "name": clean_name if clean_name else "Verified Student",
                "joining_date": str(row.get(date_col, '-')).strip() if date_col else "-"
            }
    log.info(f"ERP cache built: {len(match_map)} converted phone numbers indexed.")
    return match_map


# ==============================================================================
# COUNSELLOR CONTINUOUS MEMORY LAYER
# ==============================================================================

# Off since 2026-10-06. The "memory" was only the LAST call's drop-off text,
# fed into the NEXT call's analysis. That nudged the AI to find the same fault
# again (bias), and the ledger tab was updated by row number (same drift risk
# as the Master mix-up). Each call is now judged on its own recording.
USE_COUNSELLOR_MEMORY = False


def fetch_historical_memory(memory_cache, counsellor_name):
    if not USE_COUNSELLOR_MEMORY:
        return ""
    return memory_cache.get(counsellor_name.strip().lower(), "No previous structural failures caught.")


def load_memory_cache(cache_sheet):
    cache = {}
    try:
        records = cache_sheet.get_all_records()
        for row in records:
            name_key = str(row.get('counsellor_name', '')).strip().lower()
            if name_key:
                cache[name_key] = row.get('historical_blindspots', 'No previous structural failures caught.')
    except Exception as e:
        log.warning(f"Could not pre-load memory cache: {e}")
    return cache


def flush_memory_updates(cache_sheet, pending_updates):
    if not pending_updates:
        return
    try:
        records = cache_sheet.get_all_records()
        existing_index = {
            str(row.get('counsellor_name', '')).strip().lower(): idx + 2
            for idx, row in enumerate(records)
        }
        today_str = datetime.now().strftime("%Y-%m-%d")
        batch_updates = []
        new_rows = []

        for counsellor_name, blindspot_str in pending_updates.items():
            clean_blindspot = blindspot_str.replace("\n", " ").strip()[:250]
            key = counsellor_name.strip().lower()
            if key in existing_index:
                row_num = existing_index[key]
                batch_updates.append({'range': f'B{row_num}:C{row_num}', 'values': [[clean_blindspot, today_str]]})
            else:
                new_rows.append([counsellor_name, clean_blindspot, today_str])

        if batch_updates:
            cache_sheet.batch_update(batch_updates)
        for r in new_rows:
            cache_sheet.append_row(r)

        log.info(f"Memory ledger updated for {len(pending_updates)} counsellor(s).")
    except Exception as e:
        log.warning(f"Memory ledger flush skipped due to error: {e}")


# ==============================================================================
# AI ANALYSIS ENGINE
# ==============================================================================

# ==============================================================================
# BUSINESS CONSTRAINT (sab AI suggestions mein lagta hai)
# ==============================================================================
# Institution ke programs OFFLINE (classroom) hain -- online lectures / recordings
# / online suvidha hai hi NAHI. Isliye AI ko kisi bhi advice/pitch mein online
# lecture ya recording suggest nahi karni chahiye.
OFFLINE_ONLY_RULE = _cfg.FACTS_GUARDRAIL  # set in project_config.py


def _memory_block(historical_blindspots):
    if not historical_blindspots:
        return "Judge this call only on what is said in this recording."
    return (f'Known historical blindspot pattern for this counsellor (from past calls):\n'
            f'"{historical_blindspots}"\nUse this only as context to spot recurring patterns -- '
            f'do not force-fit it if this specific call shows something different.')


def build_system_instruction(counsellor_name, conversion_tag, historical_blindspots):
    return f"""
You are an elite Sales Quality Auditor and Performance Coach for
{_cfg.BUSINESS_CONTEXT}.

{OFFLINE_ONLY_RULE}

Your task is to listen to this sales call recording between the counsellor
'{counsellor_name}' and a prospective student, then map it against the known
database status: '{conversion_tag}'.

{_memory_block(historical_blindspots)}

DIRECTIONS (guidance, not rigid rules -- use your own deep judgment):
1. Language: The call might be in Hindi, English, or Hinglish. Understand the
   core context deeply regardless of language switching mid-call. WRITE EVERY
   FIELD IN {_cfg.OUTPUT_LANGUAGE.upper()} (no Hindi or Hinglish), short and direct.
2. Think holistically. Really understand what happened on this call -- the
   student's real situation, emotions, and what actually drove the outcome --
   before filling the fields. Do not answer mechanically.
3. Evaluation Metrics: Give professional scores out of 10.0 using your holistic
   judgment (consider rapport, needs discovery, objection handling, closing).
4. Business Outcome Alignment:
   - If conversion_tag is 'Converted (Yes)', extract the exact psychological
     trigger or pitch angle that won the student.
   - If conversion_tag is 'Not Converted', dissect the exact friction point,
     objection drop-off leakage, or missing follow-up trigger.
5. If the audio is mostly silence, dead air, or not an actual sales
   conversation, set every score to 0 and clearly say so in
   "counsellor_winning_strike".

You must return exactly a valid JSON object matching the schema below. Do not
wrap the response in ```json or any markdown blocks. Output pure raw text
string starting with {{ and ending with }}.

Required Schema:
{{
  "call_description": "A clear 3-5 sentence plain-language summary of what ACTUALLY happened on this call: the student's situation, what they wanted, the main things discussed, how the counsellor responded, and how the call ended. Write it so anyone reading later understands the call without hearing it.",
  "student_persona": "Define student background clearly (e.g., Working Professional looking for Upskilling, Final Year B.Tech Student, Parent inquiring for Child)",
  "core_resistance": "Primary objection raised (e.g., High Course Fee, Placement Guarantees, Checking other competitors, Time commitment issue)",
  "admission_attribution": "Attribution model (e.g., 'Counsellor-Led Conversion' if counsellor convinced them, 'Student-Led (High Intent)' if student was already sold)",
  "counsellor_winning_strike": "Detailed analysis of what the counsellor did exceptionally well. If the call showed no real strength, write 'None observed' (do not criticise the pitch here)",
  "the_drop_off_leakage": "The exact moment or objection where the lead was lost or dropped. If Converted, write 'None - Successfully handled to closure'",
  "objection_handling_score": 8.5,
  "closing_skill_score": 7.0,
  "overall_pitch_score": 7.8,
  "next_action_playbook": "Customized actionable training feedback tailored specifically for {counsellor_name} to patch their pipeline leakage",
  "huddle_script": "One short line, in plain English, that {counsellor_name} should say in the next call to handle similar resistance"
}}
"""


def resolve_mime_type(file_name):
    lower = file_name.lower().strip()
    if lower.endswith('.wav'):
        return 'audio/wav'
    if lower.endswith(('.m4a', '.mp4')):
        return 'audio/mp4'
    if lower.endswith('.aac'):
        return 'audio/aac'
    if lower.endswith('.ogg'):
        return 'audio/ogg'
    if lower.endswith('.flac'):
        return 'audio/flac'
    return 'audio/mp3'


def backoff_sleep(attempt, reason=""):
    delay = min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS)
    delay = delay * (0.7 + random.random() * 0.6)
    log.warning(f"Backing off {delay:.1f}s ({reason}) [attempt {attempt + 1}]")
    time.sleep(delay)


def upload_audio_to_gcs(gcs_bucket, audio_bytes, mime_type, file_name, counsellor_name):
    safe_name = re.sub(r'[^A-Za-z0-9_.-]', '_', file_name)
    blob_path = f"{GCS_STAGING_PREFIX}/{counsellor_name}/{int(time.time())}_{random.randint(1000,9999)}_{safe_name}"
    blob = gcs_bucket.blob(blob_path)
    blob.upload_from_string(audio_bytes, content_type=mime_type)
    gcs_uri = f"gs://{gcs_bucket.name}/{blob_path}"
    return gcs_uri, blob


def cleanup_gcs_blob(blob):
    try:
        blob.delete()
    except Exception:
        pass


def build_audio_part(gcs_bucket, audio_bytes, mime_type, file_name, counsellor_name):
    size_mb = len(audio_bytes) / (1024 * 1024)
    if size_mb <= INLINE_UPLOAD_THRESHOLD_MB:
        part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)
        return part, (lambda: None)
    else:
        gcs_uri, blob = upload_audio_to_gcs(gcs_bucket, audio_bytes, mime_type, file_name, counsellor_name)
        part = types.Part.from_uri(file_uri=gcs_uri, mime_type=mime_type)
        return part, (lambda: cleanup_gcs_blob(blob))


def analyze_call_recording(ai_client, gcs_bucket, audio_bytes, mime_type, file_name,
                            counsellor_name, conversion_tag, historical_blindspots):
    system_instruction = build_system_instruction(counsellor_name, conversion_tag, historical_blindspots)
    usage_log.set_context(counsellor_name, file_name)

    last_error = None
    for attempt in range(MAX_RETRIES):
        cleanup = lambda: None
        try:
            audio_part, cleanup = build_audio_part(gcs_bucket, audio_bytes, mime_type, file_name, counsellor_name)

            response = call_with_deadline(lambda: ai_client.models.generate_content(
                model=GEMINI_MODEL,
                contents=[audio_part, system_instruction],
                config=types.GenerateContentConfig(labels={"app": "counsellors-ai"},
                    response_mime_type="application/json",
                    temperature=0.2,
                    thinking_config=audio_thinking_config(types),
                    safety_settings=[
                        types.SafetySetting(category="HARM_CATEGORY_HATE_SPEECH", threshold="BLOCK_NONE"),
                        types.SafetySetting(category="HARM_CATEGORY_HARASSMENT", threshold="BLOCK_NONE"),
                        types.SafetySetting(category="HARM_CATEGORY_SEXUALLY_EXPLICIT", threshold="BLOCK_NONE"),
                        types.SafetySetting(category="HARM_CATEGORY_DANGEROUS_CONTENT", threshold="BLOCK_NONE")
                    ]
                )
            ))

            cleanup()

            if response and response.text:
                response_text = response.text.strip()
                response_text = re.sub(r'^```(json)?', '', response_text).strip()
                response_text = re.sub(r'```$', '', response_text).strip()
                ai_data = json.loads(response_text)
                return ai_data
            else:
                raise RuntimeError("Empty response text from Gemini.")

        except AICallTimeout as e:
            cleanup()
            log.error(f"{file_name}: {e}. Will retry on the next run.")
            raise RuntimeError(f"Timed out: {e}")
        except Exception as e:
            last_error = e
            err_str = str(e)
            cleanup()

            if "429" in err_str or "ResourceExhausted" in err_str or "RESOURCE_EXHAUSTED" in err_str:
                backoff_sleep(attempt, "rate limit")
            elif "503" in err_str or "UNAVAILABLE" in err_str:
                backoff_sleep(attempt, "service unavailable")
            elif "400" in err_str or "INVALID_ARGUMENT" in err_str:
                log.error(f"Non-retryable error for {file_name}: {err_str[:300]}")
                raise RuntimeError(f"Non-retryable INVALID_ARGUMENT: {err_str[:300]}")
            elif "403" in err_str or "PERMISSION_DENIED" in err_str:
                # Billing/quota issue -- retrying WILL fail again and burn money.
                # Mark file as ERROR immediately and let daily run resume from
                # state DB once the billing/quota situation is resolved.
                log.error(f"Non-retryable 403/PERMISSION_DENIED for {file_name}: "
                          f"{err_str[:200]} (likely billing/quota -- daily run will "
                          f"retry once it is resolved)")
                raise RuntimeError(f"Non-retryable 403/PERMISSION_DENIED: {err_str[:200]}")
            else:
                log.warning(f"Unrecognized error for {file_name}: {err_str[:300]}")
                backoff_sleep(attempt, f"error: {err_str[:80]}")

    raise RuntimeError(f"All {MAX_RETRIES} attempts failed. Last error: {last_error}")


# ==============================================================================
# GOOGLE DRIVE HELPERS
# ==============================================================================

def download_drive_file(drive_service, file_id, file_name, max_retries=3):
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
            if attempt < max_retries - 1:
                backoff_sleep(attempt, f"drive download retry ({file_name})")
            else:
                raise RuntimeError(f"Drive download failed after {max_retries} attempts: {e}")


def extract_phone_from_filename(file_name):
    if file_name is None:
        return None
    digit_blocks = re.findall(r'\d+', str(file_name))
    for block in digit_blocks:
        if len(block) >= 10 and not block.startswith("20"):
            return block[-10:]
    return None


DRIVE_LIST_MAX_ATTEMPTS = 5
_TRANSIENT_MARKERS = ("internal error", "backenderror", "ratelimit", "userratelimit",
                      "quotaexceeded", "timeout", "timed out", "connection",
                      "500", "502", "503", "504", "429")


def _is_transient(err):
    """Drive ki aisi galti jo apne aap theek ho jaati hai (server hiccup /
    rate limit) -- ispe retry karna chahiye, marna nahi."""
    s = f"{type(err).__name__} {err}".lower()
    return any(m in s for m in _TRANSIENT_MARKERS)


def drive_list_with_retry(request_builder, what):
    """Drive ki listing call ko retry ke saath chalata hai.

    KYUN (2026-09-09 ko asli crash hua tha): folder listing par koi retry NAHI
    tha, sirf audio download/analysis par tha. Drive ne ek folder pe transient
    `HttpError 500 "Internal Error"` de diya aur 172 MINUTE ka poora run mar
    gaya (`list_subfolders` -> files().list()). Analysis ka kaam bacha tha
    (state DB per-file save hota hai) par baaki folders scan hi nahi hue.

    Ab: transient error par exponential backoff se {n} baar retry. Phir bhi na
    chale to us EK folder ko chhod ke aage badhte hain (khaali list) aur LOUD
    warning log karte hain -- kyunki ek folder ke liye poora run marna bahut
    mehnga hai. Files kahin nahi jaati; agli run me wo folder dobara scan hoga.
    """.replace("{n}", str(DRIVE_LIST_MAX_ATTEMPTS))
    for attempt in range(DRIVE_LIST_MAX_ATTEMPTS):
        try:
            return request_builder().execute()
        except Exception as e:
            last = e
            if attempt < DRIVE_LIST_MAX_ATTEMPTS - 1 and _is_transient(e):
                backoff_sleep(attempt, f"Drive listing ({what}): {e}")
                continue
            break
    log.error(f"!!! Drive listing FAIL ({what}) after {DRIVE_LIST_MAX_ATTEMPTS} "
              f"attempts: {last}. Is folder ko is run me SKIP kar rahe hain "
              f"(baaki pipeline chalti rahegi); agli run me dobara try hoga.")
    return {}


def list_counsellor_subfolders(drive_service, main_folder_id):
    folder_query = (f"'{main_folder_id}' in parents and "
                     f"mimeType = 'application/vnd.google-apps.folder' and trashed = false")
    result = drive_list_with_retry(
        lambda: drive_service.files().list(q=folder_query, fields="files(id, name)",
                                           pageSize=200),
        f"counsellor folders in {main_folder_id}")
    return result.get('files', [])


def list_subfolders(drive_service, folder_id):
    folder_query = (f"'{folder_id}' in parents and "
                     f"mimeType = 'application/vnd.google-apps.folder' and trashed = false")
    result = drive_list_with_retry(
        lambda: drive_service.files().list(q=folder_query, fields="files(id, name)",
                                           pageSize=500),
        f"subfolders of {folder_id}")
    return result.get('files', [])


def list_audio_files_direct(drive_service, folder_id):
    """Ek folder ki saari audio files (paginated).

    NOTE: pehle iska `except` sirf 10 second so kar ke `while True` me wapas
    chala jaata tha -- agar galti permanent hoti (permission/deleted folder) to
    ye HAMESHA ke liye loop karta rehta aur pipeline chup-chaap latak jaati.
    Ab retry bounded hai (drive_list_with_retry), aur na chale to us folder ko
    chhod ke aage badh jaate hain."""
    all_files = []
    page_token = None
    file_query = (f"'{folder_id}' in parents and "
                  f"(mimeType contains 'audio/' or name contains '.mp3' or "
                  f"name contains '.m4a' or name contains '.wav' or name contains '.ogg') "
                  f"and trashed = false")
    while True:
        token = page_token
        files_result = drive_list_with_retry(
            lambda: drive_service.files().list(
                q=file_query,
                fields="nextPageToken, files(id, name, webViewLink, createdTime, size)",
                pageSize=1000,
                pageToken=token),
            f"audio files in {folder_id}")
        all_files.extend(files_result.get('files', []))
        page_token = files_result.get('nextPageToken')
        if not page_token:
            break
        time.sleep(0.3)
    return all_files

def list_audio_files_in_folder(drive_service, folder_id, _depth=0, _max_depth=6):
    if _depth > _max_depth:
        log.warning(f"Max folder depth ({_max_depth}) reached, stopping recursion at this branch.")
        return []

    all_files = list_audio_files_direct(drive_service, folder_id)

    subfolders = list_subfolders(drive_service, folder_id)
    for sub in subfolders:
        time.sleep(0.15)
        nested_files = list_audio_files_in_folder(drive_service, sub['id'], _depth=_depth + 1, _max_depth=_max_depth)
        all_files.extend(nested_files)

    return all_files


# ==============================================================================
# PERFORMANCE DASHBOARD BUILDER
# ==============================================================================

DASHBOARD_HEADERS = [
    "counsellor_name", "total_calls_analyzed", "converted_calls", "not_converted_calls",
    "conversion_rate_pct", "avg_objection_handling_score", "avg_closing_skill_score",
    "avg_overall_pitch_score", "most_common_drop_off_leakage", "recommended_focus_area",
    "ai_coaching_insight", "trainable_action"
]

MAX_CALLS_FOR_INSIGHT = 15


def generate_counsellor_insight(ai_client, counsellor_name, group_df):
    sample = group_df.tail(MAX_CALLS_FOR_INSIGHT)

    call_summaries = []
    for _, row in sample.iterrows():
        call_summaries.append(
            f"- Tag: {row.get('conversion_tag', '-')} | "
            f"Persona: {row.get('student_persona', '-')} | "
            f"Resistance: {row.get('core_resistance', '-')} | "
            f"Winning strike: {row.get('counsellor_winning_strike', '-')} | "
            f"Drop-off: {row.get('the_drop_off_leakage', '-')} | "
            f"Scores (obj/close/overall): {row.get('objection_handling_score', '-')}/"
            f"{row.get('closing_skill_score', '-')}/{row.get('overall_pitch_score', '-')}"
        )
    calls_text = "\n".join(call_summaries)

    prompt = f"""
You are a senior sales performance coach reviewing call analysis data for a
counsellor named '{counsellor_name}' at an educational institution.

Below is structured data extracted from their last {len(sample)} sales calls:

{calls_text}

Write a short, direct, personal coaching paragraph (3-5 sentences) addressed
to {counsellor_name} as if you are their manager giving 1-on-1 feedback.
Cover: (1) what pattern you notice across these calls (strength or recurring
mistake), (2) the single biggest thing holding back their conversions, and
(3) one specific, actionable change to try in their next calls. Be specific
and reference the actual patterns in the data above, not generic sales
advice. Write in a natural mix of Hindi and English (Hinglish) if the data
suggests Hindi-speaking students, otherwise plain English. Do not use
markdown formatting - plain text only, ready to paste into a spreadsheet cell.
"""

    try:
        response = ai_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=[prompt],
            config=types.GenerateContentConfig(labels={"app": "counsellors-ai"},temperature=0.4)
        )
        if response and response.text:
            return response.text.strip().replace("\n", " ")
    except Exception as e:
        log.warning(f"Could not generate AI insight for {counsellor_name}: {e}")

    return "Insight generation failed - will retry on next dashboard rebuild."


def generate_trainable_action(ai_client, counsellor_name, group_df):
    """Ek SIMPLE, EK-LINE action item - 'isko kya bolna hai aur kaise train
    karna hai' - taaki KOI BHI (HR, naya trainer, manager) padh ke turant
    samajh jaaye, bina kisi sales-jargon ke. ai_coaching_insight se ALAG hai:
    insight 'kya pattern hai' batata hai (lamba paragraph), yeh seedha
    'training session mein kya karna hai' batata hai (ek simple line)."""

    sample = group_df.tail(MAX_CALLS_FOR_INSIGHT)

    call_summaries = []
    for _, row in sample.iterrows():
        call_summaries.append(
            f"- Tag: {row.get('conversion_tag', '-')} | "
            f"Resistance: {row.get('core_resistance', '-')} | "
            f"Drop-off: {row.get('the_drop_off_leakage', '-')} | "
            f"Scores (obj/close/overall): {row.get('objection_handling_score', '-')}/"
            f"{row.get('closing_skill_score', '-')}/{row.get('overall_pitch_score', '-')}"
        )
    calls_text = "\n".join(call_summaries)

    prompt = f"""
You are explaining to an HR person (who knows NOTHING about sales jargon)
exactly what training session to set up for a counsellor named
'{counsellor_name}'. Below is their recent call data:

{calls_text}

Write EXACTLY ONE sentence (max 25 words) in extremely simple, everyday
language - the kind a non-sales person would fully understand on first read.
No sales jargon (avoid words like "objection handling", "value proposition",
"closing technique", "rebuttal", "pitch"). Instead describe WHAT TO TELL
THE COUNSELLOR and WHAT TO PRACTICE, in plain words.

GOOD examples (simple, clear, anyone understands):
- "Practice mock calls where the student says the fees are too high, and
  train them to explain the course value calmly instead of repeating the
  price."
- "Role-play a call where the parent asks for time to think, and teach them
  to politely ask for a clear date instead of letting the call end vaguely."
- "Have them shadow a senior counsellor's call to learn how to end the
  conversation with a clear next step instead of leaving it open-ended."

BAD examples (too much jargon, avoid this style):
- "Train on objection handling for price-sensitive leads using value-based
  rebuttals."
- "Focus on closing technique optimization for high-intent prospects."

Return ONLY the one plain-language sentence. No markdown, no preamble, no
labels - just the sentence itself, ready to read out loud to anyone.
"""

    try:
        response = ai_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=[prompt],
            config=types.GenerateContentConfig(labels={"app": "counsellors-ai"},temperature=0.3)
        )
        if response and response.text:
            return response.text.strip().replace("\n", " ")
    except Exception as e:
        log.warning(f"Could not generate trainable action for {counsellor_name}: {e}")

    return "Action generation failed - will retry on next dashboard rebuild."


def ensure_tab_exists(spreadsheet, tab_name, headers, rows=1000, cols=20):
    try:
        return spreadsheet.worksheet(tab_name)
    except gspread.exceptions.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=tab_name, rows=rows, cols=cols)
        ws.append_row(headers)
        return ws


def build_performance_dashboard(target_ss, ai_client):
    log.info("Rebuilding Performance Dashboard...")
    master_sheet = target_ss.worksheet(TARGET_TAB_NAME)
    records = master_sheet.get_all_records()

    if not records:
        log.info("No records yet, skipping dashboard build.")
        return

    df = pd.DataFrame(records)
    required_cols = ["counsellor_name", "conversion_tag", "objection_handling_score",
                      "closing_skill_score", "overall_pitch_score", "the_drop_off_leakage", "ai_status"]
    for c in required_cols:
        if c not in df.columns:
            log.warning(f"Dashboard skipped: missing column '{c}' in master sheet.")
            return

    df = df[df["ai_status"].astype(str).str.upper() == "COMPLETED"]
    if df.empty:
        log.info("No completed rows yet, skipping dashboard build.")
        return

    for score_col in ["objection_handling_score", "closing_skill_score", "overall_pitch_score"]:
        df[score_col] = pd.to_numeric(df[score_col], errors="coerce")

    dashboard_rows = []
    counsellor_groups = list(df.groupby("counsellor_name"))
    log.info(f"Generating AI coaching insights for {len(counsellor_groups)} counsellors...")

    for idx, (counsellor_name, group) in enumerate(counsellor_groups, start=1):
        total_calls = len(group)
        converted = (group["conversion_tag"] == "Converted (Yes)").sum()
        not_converted = (group["conversion_tag"] == "Not Converted").sum()
        conversion_rate = round((converted / total_calls) * 100, 1) if total_calls else 0

        avg_obj = round(group["objection_handling_score"].mean(), 2)
        avg_close = round(group["closing_skill_score"].mean(), 2)
        avg_overall = round(group["overall_pitch_score"].mean(), 2)

        not_converted_group = group[group["conversion_tag"] == "Not Converted"]
        leakages = not_converted_group["the_drop_off_leakage"].dropna()
        leakages = leakages[~leakages.str.contains("None", na=False)]
        most_common_leakage = leakages.mode().iloc[0] if not leakages.empty else "Insufficient data"

        if avg_close < 6 and avg_obj >= 6:
            focus_area = "Closing technique - good rapport but failing to seal the deal"
        elif avg_obj < 6:
            focus_area = "Objection handling - struggling against pushback"
        elif conversion_rate < 30:
            focus_area = "Overall pitch structure - low conversion despite decent scores"
        else:
            focus_area = "Maintain consistency - performing well"

        log.info(f"  [{idx}/{len(counsellor_groups)}] Generating insight for {counsellor_name}...")
        ai_insight = generate_counsellor_insight(ai_client, counsellor_name, group)

        log.info(f"  [{idx}/{len(counsellor_groups)}] Generating trainable action for {counsellor_name}...")
        trainable_action = generate_trainable_action(ai_client, counsellor_name, group)

        dashboard_rows.append([
            counsellor_name, total_calls, int(converted), int(not_converted),
            conversion_rate, avg_obj, avg_close, avg_overall,
            most_common_leakage, focus_area, ai_insight, trainable_action
        ])

    dashboard_rows.sort(key=lambda r: r[4], reverse=True)

    dashboard_sheet = ensure_tab_exists(target_ss, DASHBOARD_TAB_NAME, DASHBOARD_HEADERS)
    dashboard_sheet.clear()
    dashboard_sheet.append_row(DASHBOARD_HEADERS)
    if dashboard_rows:
        dashboard_sheet.append_rows(dashboard_rows)

    log.info(f"Dashboard rebuilt: {len(dashboard_rows)} counsellors summarized (with AI coaching insights + trainable actions).")


# ==============================================================================
# MASTER SHEET HEADER
# ==============================================================================

MASTER_HEADERS = [
    "counsellor_name", "file_name", "recording_link", "call_date", "student_phone",
    "student_name", "conversion_tag", "joining_date", "student_persona", "core_resistance",
    "admission_attribution", "counsellor_winning_strike", "the_drop_off_leakage",
    "objection_handling_score", "closing_skill_score", "overall_pitch_score",
    "next_action_playbook", "huddle_script", "ai_status", "call_description"
]

# Last column letter (MASTER_HEADERS ki length se) -- update ranges dynamic rakhne ke liye.
MASTER_LAST_COL = chr(ord("A") + len(MASTER_HEADERS) - 1)


def row_data_to_dict(row_list):
    return dict(zip(MASTER_HEADERS, row_list))


# ==============================================================================
# CORE EXECUTION PIPELINE
# ==============================================================================

def run_pipeline():
    start_time = time.time()
    log.info("=" * 70)
    log.info("PIPELINE RUN STARTED")
    log.info("=" * 70)

    init_state_db()
    new_upload_cutoff = get_new_upload_cutoff()
    g_client, drive_service, ai_client, gcs_bucket = init_enterprise_services()
    erp_ledger = build_erp_sync_cache(g_client)

    target_ss = g_client.open_by_key(TARGET_SPREADSHEET_ID)
    target_sheet = ensure_tab_exists(target_ss, TARGET_TAB_NAME, MASTER_HEADERS)
    cache_sheet = ensure_tab_exists(target_ss, CACHE_TAB_NAME,
                                    ["counsellor_name", "historical_blindspots", "last_updated"])

    # Master header ko MASTER_HEADERS ke saath sync karo -- agar naya column
    # (jaise call_description) add hua ho to existing sheet ke header row mein
    # bhi aa jaye. Purani rows ki data waisi hi rehti hai (naya column blank).
    try:
        current_header = target_sheet.row_values(1)
        if current_header != MASTER_HEADERS:
            target_sheet.batch_update([{"range": f"A1:{MASTER_LAST_COL}1", "values": [MASTER_HEADERS]}])
            log.info("Master header synced with latest MASTER_HEADERS (new column added).")
    except Exception as e:
        log.warning(f"Could not sync Master header: {e}")

    log.info("Indexing existing rows from dashboard spreadsheet...")
    existing_rows = target_sheet.get_all_records()
    master_row_index = index_master_rows(existing_rows)

    try:
        with open(PENDING_ANALYSIS_CACHE_PATH, "r", encoding="utf-8") as f:
            loaded_pending_cache = json.load(f)
        pending_analysis_cache = (
            loaded_pending_cache
            if isinstance(loaded_pending_cache, dict)
            and loaded_pending_cache.get("_v") == PENDING_CACHE_VERSION
            else {}
        )
    except FileNotFoundError:
        pending_analysis_cache = {}
    except (OSError, json.JSONDecodeError) as cache_err:
        log.warning(f"Could not read pending-analysis cache: {cache_err}")
        pending_analysis_cache = {}

    memory_cache = load_memory_cache(cache_sheet)
    aging_threshold = datetime.now() - timedelta(days=AGING_THRESHOLD_DAYS)

    stats = {"processed": 0, "skipped_recent": 0, "errors": 0, "already_done": 0,
             "recovered": 0, "deferred_known": 0, "no_phone": 0}

    analysed_in_run = {}   # (counsellor, file name, size) -> analysis, so a duplicate upload is not paid for twice

    log.info("Sweeping active counsellor subdirectories inside Google Drive...")
    counsellor_folders = list_counsellor_subfolders(drive_service, MAIN_FOLDER_ID)
    log.info(f"Found {len(counsellor_folders)} counsellor folders.")

    completed_file_states = get_completed_file_states()
    completed_file_ids = set(completed_file_states)

    for subfolder in counsellor_folders:
        # One spelling per person (folder renames / case / spaces), see counsellor_names.py
        counsellor_name = canonical_name(subfolder['name'])
        folder_id = subfolder['id']
        log.info(f"--- Accessing folder: {counsellor_name} ---")
        sys.stdout.flush()

        try:
            all_drive_files = list_audio_files_in_folder(drive_service, folder_id)
        except Exception as folder_err:
            # Ek folder crash ho to baaki bach jayein (2026-09-29 ko Ayesha
            # folder pe pipeline silent death hua tha -- Drive permission /
            # network glitch se). Log karke aage badhein.
            log.error(f"[{counsellor_name}] folder sweep FAILED, skipping: {folder_err}")
            stats["errors"] += 1
            sys.stdout.flush()
            sys.stderr.flush()
            continue

        log.info(f"{counsellor_name}: {len(all_drive_files)} recordings found in Drive.")
        sys.stdout.flush()

        # Master writes are queued here and flushed by write_master_rows_safely,
        # which re-checks each row's recording link right before writing.
        pending_writes = []
        pending_memory_updates = {}

        def flush_pending_writes():
            write_master_rows_safely(target_sheet, pending_writes, MASTER_LAST_COL, log)
            pending_writes.clear()

        for file_meta in all_drive_files:
            file_id = file_meta['id']
            file_name = file_meta['name']
            rec_link = file_meta.get('webViewLink') or f"https://drive.google.com/open?id={file_id}"

            created_date_raw = "-"
            extracted_phone = "-"
            student_name = "-"
            conversion_tag = "-"
            converted_date = "-"
            is_after_upload_cutoff = created_after_cutoff(
                file_meta.get("createdTime"), new_upload_cutoff
            )

            master_match = find_master_row(master_row_index, file_id, rec_link)
            state = completed_file_states.get(file_id)
            matched_row_is_complete = (
                master_match
                and str(master_match[1].get("ai_status", "")).strip().upper()
                in {"COMPLETED", "DONE"}
            )
            if not matched_row_is_complete:
                state = state or get_file_state(file_id)
                if not master_match and state and state.get("rec_link"):
                    master_match = find_master_row(
                        master_row_index, file_id, state["rec_link"]
                    )
            is_known_recording = state is not None or master_match is not None

            if master_match:
                master_row_idx, master_row = master_match
                current_ai_status = str(master_row.get("ai_status", "")).strip().upper()
                if current_ai_status in {"COMPLETED", "DONE"}:
                    if file_id not in completed_file_ids:
                        upsert_file_state(
                            file_id, file_name=file_name,
                            phone_number=normalize_phone_number(
                                master_row.get("student_phone")
                            ) or normalize_phone_number(extract_phone_from_filename(file_name)),
                            counsellor_name=canonical_name(master_row.get("counsellor_name") or counsellor_name),
                            rec_link=master_row.get("recording_link") or rec_link,
                            row_meta_json=json.dumps(sheet_row_values(
                                [master_row.get(header, "") for header in MASTER_HEADERS]
                            )),
                            status="COMPLETED",
                        )
                        completed_file_ids.add(file_id)
                    stats["already_done"] += 1
                    continue

            saved_ai_data = None
            if state and state.get("ai_data_json"):
                try:
                    saved_ai_data = json.loads(state["ai_data_json"])
                    if not isinstance(saved_ai_data, dict):
                        saved_ai_data = None
                except (TypeError, ValueError):
                    saved_ai_data = None
            cached_full = None
            if state and not saved_ai_data:
                cached_full = get_cached_analysis(file_id)
            if not saved_ai_data and isinstance(cached_full, dict):
                saved_ai_data = cached_full
            cached_pending_ai = analysis_from_pending_cache(
                pending_analysis_cache.get(file_id)
            )

            reusable_analysis = saved_ai_data or cached_full or cached_pending_ai
            # The same recording is often in Drive twice (re-uploaded, same name and size). It was
            # analysed again each time: 177 repeats in 4,103 logged analyses. Reuse it within a run.
            dup_key = (counsellor_name, file_name, str(file_meta.get("size", "")))
            if not reusable_analysis and dup_key in analysed_in_run:
                reusable_analysis = analysed_in_run[dup_key]
                log.info(f"Same recording already analysed in this run ({file_name}) -- reusing it.")
            if state and state["status"] == "COMPLETED":
                restored_row = completed_row_from_json(
                    state.get("row_meta_json"), len(MASTER_HEADERS), rec_link
                )
                if restored_row:
                    restored_link = restored_row[2] or rec_link
                    restored_row[2] = restored_link
                    pending_writes.append({
                        "file_id": file_id, "recording_link": restored_link,
                        "file_name": restored_row[1], "values": restored_row,
                    })
                    for key in recording_identity_keys(file_id, restored_link):
                        master_row_index.setdefault(
                            key, (master_match[0] if master_match else None,
                                  dict(zip(MASTER_HEADERS, restored_row)))
                        )
                    completed_file_ids.add(file_id)
                    stats["recovered"] += 1
                    log.info(f"Recovered saved analysis for {file_name} without Gemini.")
                    if len(pending_writes) >= SHEET_WRITE_BATCH_SIZE:
                        flush_pending_writes()
                    continue

                if not saved_ai_data:
                    log.error(
                        f"{file_name} is COMPLETED in state but has no Master row or "
                        "recoverable analysis; refusing to spend Gemini and skipping."
                    )
                    stats["errors"] += 1
                    continue

            try:
                created_date_raw = file_meta['createdTime'].split('T')[0]
                rec_date = datetime.strptime(created_date_raw, "%Y-%m-%d")
                age_days = (datetime.now() - rec_date).days
                if state and not state.get("created_time"):
                    upsert_file_state(file_id, created_time=file_meta.get("createdTime"))

                extracted_phone = extract_phone_from_filename(file_name)
                if not extracted_phone:
                    extracted_phone = "-"
                    stats["no_phone"] += 1
                    upsert_file_state(file_id, file_name=file_name, phone_number=None,
                                       counsellor_name=counsellor_name,
                                       rec_link=rec_link, status="SKIPPED_RECENT",
                                       last_error="No phone number found in filename")
                    continue

                phone_key = normalize_phone_number(extracted_phone)

                if phone_key in erp_ledger:
                    conversion_tag = recording_conversion_tag(erp_hit=True)
                    student_name = erp_ledger[phone_key]['name']
                    converted_date = erp_ledger[phone_key]['joining_date']
                else:
                    prior_touch = has_prior_phone_touch(phone_key)
                    if rec_date < aging_threshold and not prior_touch:
                        student_name = "Unknown Prospect"
                        converted_date = "-"
                        conversion_tag = recording_conversion_tag(erp_hit=False)
                    elif rec_date < aging_threshold and prior_touch:
                        student_name = "Follow-up Prospect"
                        converted_date = "-"
                        conversion_tag = recording_conversion_tag(erp_hit=False)
                        log.info(f"Keeping same-phone follow-up touchpoint {file_name} in Master "
                                 f"(prior touch already exists for {phone_key})")
                    else:
                        # 15-day buffer mein hai -> SKIPPED_RECENT. Sirf mark
                        # karo, abhi analyze NAHI karte (conversion_predictor
                        # 15 din baad karega jab outcome clear hoga -- warna
                        # aaj lakhon pending files pe Gemini call lag jayega
                        # jo waste hai).
                        stats["skipped_recent"] += 1
                        if not state:
                            if is_after_upload_cutoff:
                                upsert_file_state(
                                    file_id, file_name=file_name, phone_number=phone_key,
                                    counsellor_name=counsellor_name, rec_link=rec_link,
                                    status="SKIPPED_RECENT",
                                    created_time=file_meta.get("createdTime"),
                                )
                            else:
                                upsert_file_state(
                                    file_id, file_name=file_name, phone_number=phone_key,
                                    counsellor_name=counsellor_name, rec_link=rec_link,
                                    status="DEFERRED_BASELINE", attempts=0,
                                    last_error=(
                                        "Recording predates new-upload baseline; "
                                        "not enrolled in pending workflow."
                                    ),
                                )
                                stats["deferred_known"] += 1
                                log.warning(
                                    f"Deferring pre-baseline recording {file_name}; "
                                    "it will not be analyzed after the buffer."
                                )
                        continue

                action = recording_analysis_action(
                    file_status=state.get("status") if state else None,
                    age_days=age_days,
                    erp_hit=phone_key in erp_ledger,
                    master_completed=False,
                    is_after_cutoff=is_after_upload_cutoff,
                    has_saved_analysis=bool(reusable_analysis),
                )
                if action == "wait_buffer":
                    stats["skipped_recent"] += 1
                    continue
                if action == "defer":
                    stats["deferred_known"] += 1
                    log.warning(
                        f"Deferring {file_name}: state={state.get('status') if state else 'new'}, "
                        f"age={age_days}d, no reusable analysis or eligible pending state; "
                        "Gemini will not be called."
                    )
                    continue

                def analyze_new_recording():
                    log.info(f"Analyzing new recording: {file_name} | Tag: {conversion_tag}")
                    upsert_file_state(
                        file_id, file_name=file_name, phone_number=phone_key,
                        counsellor_name=counsellor_name, rec_link=rec_link,
                        status="PROCESSING",
                        attempts=(state["attempts"] + 1) if state else 1,
                    )
                    historical_blindspots = fetch_historical_memory(
                        memory_cache, counsellor_name
                    )
                    audio_bytes = download_drive_file(drive_service, file_id, file_name)
                    return analyze_call_recording(
                        ai_client, gcs_bucket, audio_bytes, resolve_mime_type(file_name),
                        file_name, counsellor_name, conversion_tag, historical_blindspots
                    )

                ai_data, analysis_source = analyze_or_reuse(
                    is_known_recording=is_known_recording,
                    cached_analysis=reusable_analysis,
                    analyzer=analyze_new_recording,
                    is_after_cutoff=is_after_upload_cutoff,
                    allow_known=action == "analyze" and is_known_recording,
                    allow_pre_cutoff=(
                        action == "analyze" and not is_after_upload_cutoff
                    ),
                )
                if analysis_source == "deferred":
                    stats["deferred_known"] += 1
                    log.warning(
                        f"Deferring previously-seen recording {file_name}: no reusable "
                        "analysis is saved; Gemini will not be called for this Drive ID."
                    )
                    continue
                if analysis_source == "reused":
                    log.info(f"Saved analysis cache hit for {file_name} -- skipping Gemini call.")
                    ai_data = {k: v for k, v in ai_data.items() if not k.startswith("_")}
                    if reusable_analysis is cached_pending_ai:
                        ai_data["_tag"] = conversion_tag
                        cache_analysis(file_id, ai_data)
                    ai_final_status = "Completed"
                elif analysis_source == "analyzed":
                    if not ai_data:
                        raise RuntimeError(f"Analysis returned no data for {file_name}")
                    ai_data["_tag"] = conversion_tag
                    cache_analysis(file_id, ai_data)
                    analysed_in_run[dup_key] = dict(ai_data)
                    ai_final_status = "Completed"

                new_blindspot = ai_data.get("the_drop_off_leakage", "No Fault")
                if "None" in new_blindspot or "Handled" in new_blindspot:
                    new_blindspot = ai_data.get("counsellor_winning_strike", "Consistent")
                pending_memory_updates[counsellor_name] = new_blindspot
                memory_cache[counsellor_name.strip().lower()] = new_blindspot

                stats["processed"] += 1

            except Exception as item_err:
                log.error(f"Anomaly on file {file_name}: {item_err}")
                ai_final_status = "Error-Retry"
                ai_data = {
                    "student_persona": "Review Required", "core_resistance": "API/processing error",
                    "admission_attribution": "Manual", "counsellor_winning_strike": "Inference Error",
                    "the_drop_off_leakage": "Could not process audio", "objection_handling_score": 0,
                    "closing_skill_score": 0, "overall_pitch_score": 0,
                    "next_action_playbook": "Re-run targeted scan for this file", "huddle_script": "Retry file"
                }
                attempts_so_far = (state["attempts"] if state else 0) + 1
                upsert_file_state(file_id, file_name=file_name, phone_number=normalize_phone_number(extracted_phone),
                                  counsellor_name=counsellor_name,
                                  rec_link=rec_link, status="ERROR", attempts=attempts_so_far,
                                  last_error=str(item_err)[:500])
                stats["errors"] += 1

            new_row_data = [
                counsellor_name, file_name, rec_link, created_date_raw, extracted_phone, student_name,
                conversion_tag, converted_date,
                ai_data.get("student_persona", "-"), ai_data.get("core_resistance", "-"),
                ai_data.get("admission_attribution", "-"),
                ai_data.get("counsellor_winning_strike", "-"), ai_data.get("the_drop_off_leakage", "-"),
                ai_data.get("objection_handling_score", 0), ai_data.get("closing_skill_score", 0),
                ai_data.get("overall_pitch_score", 0),
                ai_data.get("next_action_playbook", "-"), ai_data.get("huddle_script", "-"), ai_final_status,
                ai_data.get("call_description", "-")
            ]
            new_row_data = sheet_row_values(new_row_data)

            if ai_final_status == "Completed":
                upsert_file_state(file_id, file_name=file_name, phone_number=normalize_phone_number(extracted_phone),
                                  ai_data_json=json.dumps(ai_data),
                                  row_meta_json=json.dumps(new_row_data), status="COMPLETED")

            pending_writes.append({
                "file_id": file_id, "recording_link": rec_link,
                "file_name": file_name, "values": new_row_data,
            })

            for key in recording_identity_keys(file_id, rec_link):
                master_row_index.setdefault(
                    key, (master_match[0] if master_match else None,
                          dict(zip(MASTER_HEADERS, new_row_data)))
                )
            if ai_final_status == "Completed":
                completed_file_ids.add(file_id)

            log.info(f"Result: {student_name} | Status: {ai_final_status}")

            if len(pending_writes) >= SHEET_WRITE_BATCH_SIZE:
                flush_pending_writes()

        flush_pending_writes()
        if USE_COUNSELLOR_MEMORY:
            flush_memory_updates(cache_sheet, pending_memory_updates)

        log.info(f"--- Folder complete: {counsellor_name} ---")
        time.sleep(1)

    # Performance_Dashboard band kar diya -- ab naya Counsellor_Overview
    # (counsellor_overview.py) use hota hai jo Master + Predictions se accurate +
    # generalized dashboard banata hai. Yeh purana wala galat/extra AI cost tha.
    # (Purana build_performance_dashboard function code mein hai par call nahi hota.)
    # try:
    #     build_performance_dashboard(target_ss, ai_client)
    # except Exception as e:
    #     log.error(f"Dashboard build failed: {e}")

    elapsed = time.time() - start_time
    log.info("=" * 70)
    log.info(f"PIPELINE RUN COMPLETE in {elapsed/60:.1f} min | "
             f"Processed: {stats['processed']} | Already done: {stats['already_done']} | "
             f"Recovered from saved analysis: {stats['recovered']} | "
             f"Deferred known files without analysis: {stats['deferred_known']} | "
             f"Skipped (recent, awaiting ERP): {stats['skipped_recent']} | "
             f"Errors: {stats['errors']} | No phone found: {stats['no_phone']}")
    log.info("=" * 70)


if __name__ == "__main__":
    run_pipeline()
