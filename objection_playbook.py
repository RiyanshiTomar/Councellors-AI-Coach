"""
================================================================================
 OBJECTION PLAYBOOK  --  saare counsellors ke bade objections + tackle karne ka tareeka
================================================================================
Yeh ek GENERALIZED playbook banata hai (kisi EK counsellor ka nahi):
  "Poore team mein sabse zyada ye objections aa rahe hain, aur inhe
   successfully tackle kaise karna hai (jo techniques converted calls mein
   kaam aayin, unse seekha hua)."

KAISE:
  - Master_Call_Intelligence ki SAARI analyzed calls padhta hai.
  - Har call ke `core_resistance` (objection) ko ek clean BUCKET/category mein
    daalta hai (predictor ke resistance_bucket cache se -- ek call ka wording
    nahi, generalized theme).
  - Har objection ke liye nikaalta hai: kitni common hai, uski conversion rate,
    aur CONVERTED calls ke `counsellor_winning_strike` se "kya kaam aaya"
    (successful techniques) -- jise Gemini simple actionable lines mein badalta.
  - Sabse zyada aane wala objection sabse upar (frequency se rank).

  Output tab: `Objection_Playbook` (Sheet 1). Har run REBUILD hota hai, to
  jaise-jaise naya data aata hai, playbook apne aap UPDATE hota rehta hai.

RULE: Kisi existing tab/script ko touch nahi karta -- sirf Master padhta hai
aur naye tab mein likhta hai. Offline-only business rule bhi follow karta hai.

USAGE:
    python objection_playbook.py
================================================================================
"""

import project_config as _cfg
import usage_log
import os
import re
import json
import time
import logging
from collections import Counter, defaultdict

import pandas as pd
import gspread
from google.oauth2 import service_account
from google import genai
from google.genai import types

# ==============================================================================
# CONFIG
# ==============================================================================

CREDENTIALS_JSON_PATH = _cfg.CREDENTIALS_JSON_PATH  # set in project_config.py
SOURCE_SPREADSHEET_ID = _cfg.SOURCE_SPREADSHEET_ID  # set in project_config.py

MASTER_TAB = "Master_Call_Intelligence"
PLAYBOOK_TAB = "Objection_Playbook"

GEMINI_MODEL = _cfg.GEMINI_MODEL  # set in project_config.py
GEMINI_LOCATION = _cfg.GEMINI_LOCATION  # set in project_config.py

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE_PATH = os.path.join(SCRIPT_DIR, "objection_playbook.log")
CATEGORY_CACHE_PATH = os.path.join(SCRIPT_DIR, "category_cache.json")   # predictor ke resistance buckets
PLAYBOOK_CACHE_PATH = os.path.join(SCRIPT_DIR, "objection_playbook_cache.json")
PLAYBOOK_CACHE_VERSION = "v2-en"  # English output

MIN_CALLS_PER_OBJECTION = 3   # itni se kam calls wale objection noise hain -> skip
# Only the most common objections: a short list counsellors will actually read,
# and at most this many AI calls when the cache is empty.
MAX_OBJECTIONS = 25

CONVERTED_TAG = "Converted (Yes)"
NOT_CONVERTED_TAG = "Not Converted"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/cloud-platform",
]

# Offline-only business guardrail (baaki scripts jaisa) -- generalized playbook
# mein bhi galat (online course) suggest na ho.
OFFLINE_ONLY_RULE = (
    "FACTUAL GUARDRAIL (do NOT force this in): The coaching is primarily OFFLINE "
    "(in-person classroom). Students ARE also given an online course along with it "
    "(online classes run). The ONLY thing NOT provided is recorded lectures of the "
    "OFFLINE classes. Never promise recorded offline-class lectures. Base techniques "
    "on the real offline classroom program; do not bring up online/recordings unless "
    "the objection itself is about that."
)

PLAYBOOK_HEADERS = [
    "Rank", "Objection", "Calls With This Objection", "Admissions per 100 Calls",
    "Impact", "How To Handle It", "Lines That Work", "Updated On",
]


# ==============================================================================
# LOGGING
# ==============================================================================

def setup_logging():
    logger = logging.getLogger("objection_playbook")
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
# HELPERS
# ==============================================================================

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
    if isinstance(v, (list, tuple)):
        return " | ".join(str(x).strip() for x in v if str(x).strip())
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    return "-" if v is None else v


def sample_texts(series, n=25):
    """Free-text values ka unique (dedupe) sample -- AI ko theme dene ke liye."""
    seen = []
    for v in series:
        s = str(v).strip()
        if s and s != "-" and "None" not in s and s not in seen:
            seen.append(s)
        if len(seen) >= n:
            break
    return seen


def init_services():
    creds = service_account.Credentials.from_service_account_file(CREDENTIALS_JSON_PATH, scopes=SCOPES)
    g_client = gspread.authorize(creds)
    ai_client = genai.Client(vertexai=True, project=creds.project_id,
                             location=GEMINI_LOCATION, credentials=creds)
    usage_log.instrument(ai_client, "objection_playbook")
    log.info("Services initialized (Sheets, Vertex AI).")
    return g_client, ai_client


def ensure_tab(ss, tab_name, headers, rows=200, cols=20):
    try:
        return ss.worksheet(tab_name)
    except gspread.exceptions.WorksheetNotFound:
        ws = ss.add_worksheet(title=tab_name, rows=rows, cols=cols)
        ws.append_row(headers)
        return ws


def load_resistance_map():
    """Predictor ka resistance_bucket cache (objection ko clean category mein
    map karne ke liye). Na ho to khaali -> raw core_resistance use hoga."""
    if os.path.exists(CATEGORY_CACHE_PATH):
        try:
            with open(CATEGORY_CACHE_PATH, "r", encoding="utf-8") as f:
                return json.load(f).get("resistance_bucket", {})
        except Exception:
            return {}
    return {}


# ==============================================================================
# AI: ek objection ko tackle karne ke techniques (converted calls se)
# ==============================================================================

def generate_tackle(ai_client, objection, win_samples, drop_samples, conv_rate, total):
    """CONVERTED calls ke winning strikes (jo kaam aaya) + NOT-converted ke
    drop-offs (jaha ruka) ko dekh ke, is objection ko successfully tackle karne
    ke 2-3 clean actionable techniques deta hai. Defensive: fail par safe defaults."""

    def block(title, items):
        body = "\n".join(f"- {x}" for x in items) if items else "- (none)"
        return f"{title}:\n{body}"

    prompt = f"""You are a senior sales coach at an offline coaching institute. Below is a
COMMON objection that comes up in many counsellors' calls (it is not about
one counsellor).

{OFFLINE_ONLY_RULE}

OBJECTION / CHALLENGE: "{objection}"
It came up in {total} calls; {conv_rate:.0f} of every 100 converted.

{block("What worked in calls that CONVERTED", win_samples)}

{block("Where calls that did NOT convert got stuck", drop_samples)}

Using all of this, write in simple, clear English only (no Hindi or Hinglish, no jargon). Return only valid JSON:
{{
  "how_to_tackle": "2-3 short, direct lines: the best way to handle this objection, learned from the calls that converted. Practical, no jargon.",
  "example_winning_lines": "1-2 short example lines in plain English that the counsellor can say, which work for this objection."
}}
No markdown, only JSON."""
    try:
        resp = ai_client.models.generate_content(
            model=GEMINI_MODEL, contents=[prompt],
            config=types.GenerateContentConfig(labels={"app": "counsellors-ai"},response_mime_type="application/json", temperature=0.3))
        text = resp.text.strip()
        text = re.sub(r"^```(json)?", "", text).strip()
        text = re.sub(r"```$", "", text).strip()
        d = json.loads(text)
        return {
            "how_to_tackle": _cell(d.get("how_to_tackle", "-")).replace("\n", " "),
            "example_winning_lines": _cell(d.get("example_winning_lines", "-")).replace("\n", " "),
        }
    except Exception as e:
        log.warning(f"Tackle-generation fail for '{objection}': {e}")
        return {"how_to_tackle": "-", "example_winning_lines": "-"}


# ==============================================================================
# MAIN
# ==============================================================================

def main():
    start = time.time()
    log.info("=" * 70)
    log.info("OBJECTION PLAYBOOK BUILD STARTED")
    log.info("=" * 70)

    g_client, ai_client = init_services()
    ss = g_client.open_by_key(SOURCE_SPREADSHEET_ID)

    try:
        records = ss.worksheet(MASTER_TAB).get_all_records()
    except Exception as e:
        log.error(f"Could not read {MASTER_TAB}: {e}")
        return
    if not records:
        log.warning("Master khaali hai -- kuch nahi banega.")
        return

    df = pd.DataFrame(records)
    df = df[df.get("ai_status", "").astype(str).str.upper() == "COMPLETED"].copy()
    df["conversion_tag"] = df["conversion_tag"].astype(str).str.strip()
    df = df[df["conversion_tag"].isin([CONVERTED_TAG, NOT_CONVERTED_TAG])].copy()
    if df.empty:
        log.warning("Koi labeled call nahi -- playbook skip.")
        return

    resistance_map = load_resistance_map()
    # objection ko clean bucket mein daalo (cache na ho to raw text)
    df["_objection"] = df["core_resistance"].astype(str).map(
        lambda s: resistance_map.get(str(s).strip(), str(s).strip())
    )
    # bekaar/khaali objections hata do
    df = df[~df["_objection"].isin(["", "-", "nan", "None", "Uncategorized"])].copy()

    overall_rate = (df["conversion_tag"] == CONVERTED_TAG).mean() * 100
    total_calls = len(df)

    cache = _load_json_cache(PLAYBOOK_CACHE_PATH)
    if cache.get("_v") != PLAYBOOK_CACHE_VERSION:
        cache = {"_v": PLAYBOOK_CACHE_VERSION}

    groups = []
    for objection, grp in df.groupby("_objection"):
        count = len(grp)
        if count < MIN_CALLS_PER_OBJECTION:
            continue
        converted = int((grp["conversion_tag"] == CONVERTED_TAG).sum())
        conv_rate = round(converted / count * 100, 1)
        groups.append((objection, grp, count, conv_rate))

    # sabse zyada aane wala objection pehle
    groups.sort(key=lambda x: x[2], reverse=True)
    groups = groups[:MAX_OBJECTIONS]
    log.info(f"Top {len(groups)} objections kept (each in {MIN_CALLS_PER_OBJECTION}+ calls). "
             f"Overall: {overall_rate:.1f} admissions per 100 calls.")

    rows = []
    ai_calls = 0
    for rank, (objection, grp, count, conv_rate) in enumerate(groups, start=1):
        # impact (rule-based -- no AI)
        if conv_rate < overall_rate - 10 and count >= MIN_CALLS_PER_OBJECTION * 2:
            impact = "Big deal-killer: common and converts poorly. Train the team on this first."
        elif conv_rate < overall_rate:
            impact = "Hurts deals: converts below the team average."
        else:
            impact = "Common but handled well. Keep doing the same."

        # cache signature: bucket + count//20 (har ~20 nayi calls pe hi dobara AI)
        sig = f"{count // 20}"
        cached = cache.get(objection)
        if cached and cached.get("sig") == sig and cached.get("ai"):
            ai = cached["ai"]
        else:
            cv = grp[grp["conversion_tag"] == CONVERTED_TAG]
            nc = grp[grp["conversion_tag"] == NOT_CONVERTED_TAG]
            win_samples = sample_texts(cv.get("counsellor_winning_strike", pd.Series(dtype=str)))
            drop_samples = sample_texts(nc.get("the_drop_off_leakage", pd.Series(dtype=str)))
            ai = generate_tackle(ai_client, objection, win_samples, drop_samples, conv_rate, count)
            cache[objection] = {"sig": sig, "ai": ai}
            ai_calls += 1
            log.info(f"  [{rank}/{len(groups)}] '{objection}' -- tackle techniques generated.")

        rows.append([
            rank, objection, count, conv_rate, impact,
            ai["how_to_tackle"], ai["example_winning_lines"],
            time.strftime("%Y-%m-%d %H:%M"),
        ])

    # prune cache -> sirf abhi ke objections rakho
    keep = {r[1] for r in rows}
    cache = {k: v for k, v in cache.items() if k == "_v" or k in keep}
    cache["_v"] = PLAYBOOK_CACHE_VERSION
    _save_json_cache(PLAYBOOK_CACHE_PATH, cache)

    ws = ensure_tab(ss, PLAYBOOK_TAB, PLAYBOOK_HEADERS)
    ws.clear()
    ws.append_row(PLAYBOOK_HEADERS)
    if rows:
        ws.append_rows([[_cell(v) for v in r] for r in rows])

    log.info("=" * 70)
    log.info(f"OBJECTION PLAYBOOK built: {len(rows)} objections -> '{PLAYBOOK_TAB}' (Sheet 1) "
             f"in {(time.time()-start)/60:.1f} min | {ai_calls} AI-generated this run, rest cached.")
    log.info(f"Sheet: {ss.url}")
    log.info("=" * 70)


if __name__ == "__main__":
    main()
