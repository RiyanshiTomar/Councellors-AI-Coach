"""
================================================================================
 STUDENT JOURNEY  --  ek student ki poori kahani, ek hi row mein
================================================================================
PROBLEM jise yeh solve karta hai:
  Abhi har recording ek ALAG row banti hai (Master_Call_Intelligence mein), aur
  AI har call ko akela sun ke analyze karta hai. Lekin real life mein ek hi
  student (same phone number) se aksar 2-3 baar baat hoti hai -- pehli call,
  phir follow-up, phir aur follow-up. In sab ko alag-alag dekhne se poori
  kahani kabhi ek jagah nahi dikhti.

KYA KARTA HAI:
  Same phone number ki SAARI recordings ko ek "journey" mein jod deta hai --
  chronological order mein (pehle is din baat hui -> phir usi number pe agli
  recording -> usme aage yeh hua). Ek student = ek row. Us row mein:
    - poori timeline (kaunsi call kab, kya hua)
    - AI-generated journey_story (poori kahani ek paragraph mein)
    - trajectory (student garam ho raha / thanda / convert ho gaya)
    - kya badla har call ke beech
    - next best action (poore arc ko dekh ke)

  Data DONO jagah se aata hai:
    - Master_Call_Intelligence  -> already-analyzed calls (label ke saath)
    - Conversion_Predictions    -> 15-din-buffer pending calls (predicted)
  Isse ek student ki analyzed + pending, dono tarah ki calls ek hi kahani
  mein aa jaati hain.

RULE (important): Yeh script kisi bhi EXISTING tab/script ko chhuata NAHI.
  Sirf padhta hai (Master + Conversion_Predictions) aur ek NAYE tab
  `Student_Journey` (Sheet 1) mein likhta hai. Master waise ka waisa rehta hai
  (ek row per recording) -- uspe predictor + state DB idempotency tiki hai.

COST: sirf multi-touch students (>=2 recordings) pe hi Gemini call hota hai,
  aur woh bhi CACHED hai (phone + recording-links signature). Jab tak us number
  pe nayi recording na aaye, story dobara generate nahi hoti. Single-call
  students pe koi AI call nahi (unki story = us ek call ka description).

USAGE:
    python student_journey.py
================================================================================
"""

import project_config as _cfg
import os
import re
import json
import time
import logging
from datetime import datetime

import gspread
from counsellor_names import canonical_name
import usage_log
from google.oauth2 import service_account
from google import genai
from google.genai import types

# ==============================================================================
# CONFIG
# ==============================================================================

CREDENTIALS_JSON_PATH = _cfg.CREDENTIALS_JSON_PATH  # set in project_config.py
SOURCE_SPREADSHEET_ID = _cfg.SOURCE_SPREADSHEET_ID  # set in project_config.py

MASTER_TAB = "Master_Call_Intelligence"
PREDICTIONS_TAB = "Conversion_Predictions"
JOURNEY_TAB = "Student_Journey"

GEMINI_MODEL = _cfg.GEMINI_MODEL  # set in project_config.py
GEMINI_LOCATION = _cfg.GEMINI_LOCATION  # set in project_config.py

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE_PATH = os.path.join(SCRIPT_DIR, "student_journey.log")

# Journey stories cache -- phone -> {"sig": <recording-links signature>, "ai": {...}}.
# Jab tak us number pe nayi recording (naya rec_link) na aaye, signature same
# rehta hai aur AI dobara call nahi hota.
JOURNEY_CACHE_PATH = os.path.join(SCRIPT_DIR, "journey_cache.json")
JOURNEY_CACHE_VERSION = "v5"  # facts corrected + no-force guardrail -> refresh

# Safety cap: ek run mein max itni NAYI/BADLI journeys hi AI se banao (cost/time
# guardrail). Cached journeys is cap mein nahi ginti. Cap lagta hai to log karo
# (silent truncation nahi) -- baaki agli run mein ban jaayengi.
MAX_AI_JOURNEYS_PER_RUN = 400

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/cloud-platform",  # Vertex AI
]

JOURNEY_HEADERS = [
    "Student Phone", "Student Name", "Counsellors", "Calls",
    "First Call", "Last Call", "Current Status", "Direction",
    "Story So Far", "What Changed", "Next Best Action",
    "Call Timeline", "Recording Links", "Updated On",
]


# ==============================================================================
# LOGGING
# ==============================================================================

def setup_logging():
    logger = logging.getLogger("student_journey")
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
    """Sheet cell ke liye value ko safe scalar banata hai (list/dict -> string)."""
    if isinstance(v, (list, tuple)):
        return " | ".join(str(x).strip() for x in v if str(x).strip())
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    if v is None:
        return "-"
    return v


def extract_phone_from_filename(file_name):
    """Wahi logic jo intelligence_engine.py use karta hai -- filename se 10-digit
    phone nikaalta hai (year-jaise blocks skip karke)."""
    digit_blocks = re.findall(r"\d+", str(file_name))
    for block in digit_blocks:
        if len(block) >= 10 and not block.startswith("20"):
            return block[-10:]
    return None


def clean_phone(raw):
    """Kisi bhi phone string ko 10-digit key mein normalize karta hai."""
    digits = re.sub(r"\D", "", str(raw))
    return digits[-10:] if len(digits) >= 10 else None


def parse_date(s):
    """'YYYY-MM-DD' (ya usme se date) parse karta hai. Fail par None."""
    if not s or str(s).strip() in ("-", ""):
        return None
    txt = str(s).strip().split("T")[0].split(" ")[0]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(txt, fmt)
        except Exception:
            continue
    return None


def short(text, n=280):
    t = str(text or "").strip().replace("\n", " ")
    return t if len(t) <= n else t[: n - 1] + "…"


VALID_NAME_JUNK = {"-", "", "unknown prospect", "verified student", "nan"}


def pick_student_name(touches):
    for t in touches:
        nm = str(t.get("student_name", "")).strip()
        if nm.lower() not in VALID_NAME_JUNK:
            return nm
    return "-"


# ==============================================================================
# SERVICE INIT
# ==============================================================================

def init_services():
    creds = service_account.Credentials.from_service_account_file(CREDENTIALS_JSON_PATH, scopes=SCOPES)
    g_client = gspread.authorize(creds)
    ai_client = genai.Client(
        vertexai=True,
        project=creds.project_id,
        location=GEMINI_LOCATION,
        credentials=creds,
        http_options=types.HttpOptions(timeout=120_000),
    )
    usage_log.instrument(ai_client, "student_journey")
    log.info("Services initialized (Sheets, Vertex AI).")
    return g_client, ai_client


def ensure_tab_exists(spreadsheet, tab_name, headers, rows=2000, cols=20):
    try:
        ws = spreadsheet.worksheet(tab_name)
        if not ws.row_values(1):
            ws.append_row(headers)
        return ws
    except gspread.exceptions.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=tab_name, rows=rows, cols=cols)
        ws.append_row(headers)
        return ws


# ==============================================================================
# DATA LOADING  (dono jagah se: analyzed Master + pending Predictions)
# ==============================================================================

def load_master_touches(source_ss):
    """Master_Call_Intelligence ki har analyzed call ko ek 'touch' mein badalta
    hai, phone ke saath. student_phone column already hota hai."""
    try:
        ws = source_ss.worksheet(MASTER_TAB)
        records = ws.get_all_records()
    except Exception as e:
        log.warning(f"Could not read {MASTER_TAB}: {e}")
        return []

    touches = []
    for r in records:
        phone = clean_phone(r.get("student_phone", "")) or extract_phone_from_filename(r.get("file_name", ""))
        if not phone:
            continue
        touches.append({
            "phone": phone,
            "source": "analyzed",
            "date": r.get("call_date", "-"),
            "counsellor": canonical_name(r.get("counsellor_name", "-")) or "-",
            "student_name": r.get("student_name", "-"),
            "status": str(r.get("conversion_tag", "-")).strip(),
            "description": r.get("call_description", "-"),
            "resistance": r.get("core_resistance", "-"),
            "drop_off": r.get("the_drop_off_leakage", "-"),
            "winning": r.get("counsellor_winning_strike", "-"),
            "rec_link": str(r.get("recording_link", "")).strip(),
        })
    log.info(f"Master: {len(touches)} analyzed touches loaded.")
    return touches


PENDING_ANALYSIS_CACHE_PATH = os.path.join(SCRIPT_DIR, "pending_analysis_cache.json")
_pending_cache = None


def _pending_description(rec_link):
    """Call summary of a pending call, from conversion_predictor's cache (the
    Predictions tab no longer shows it). No AI call."""
    global _pending_cache
    if _pending_cache is None:
        try:
            with open(PENDING_ANALYSIS_CACHE_PATH, encoding="utf-8") as f:
                _pending_cache = json.load(f)
        except (OSError, ValueError):
            _pending_cache = {}
    m = re.search(r"/d/([A-Za-z0-9_-]+)|[?&]id=([A-Za-z0-9_-]+)", str(rec_link))
    file_id = (m.group(1) or m.group(2)) if m else ""
    entry = _pending_cache.get(file_id) if file_id else None
    return (entry or {}).get("call_description", "-") if isinstance(entry, dict) else "-"


def load_pending_touches(source_ss):
    """Conversion_Predictions ki 15-din-buffer pending calls ko touches mein
    badalta hai. Yahan phone column nahi hota -> file_name se nikaalte hain."""
    try:
        ws = source_ss.worksheet(PREDICTIONS_TAB)
        records = ws.get_all_records()
    except gspread.exceptions.WorksheetNotFound:
        log.info(f"{PREDICTIONS_TAB} tab not found yet -- pending touches skipped.")
        return []
    except Exception as e:
        log.warning(f"Could not read {PREDICTIONS_TAB}: {e}")
        return []

    touches = []
    for r in records:
        phone = extract_phone_from_filename(r.get("File Name", ""))
        if not phone:
            continue
        will = str(r.get("Follow-Up Priority", "-")).strip()
        touches.append({
            "phone": phone,
            "source": "pending",
            "date": r.get("Call Date", "-"),
            "counsellor": canonical_name(r.get("Counsellor Name", "-")) or "-",
            "student_name": "-",
            "status": f"Awaiting result (follow-up priority: {will})" if will not in ("-", "") else "Pending",
            "description": (r.get("Call Description")
                            or _pending_description(r.get("Recording Link", ""))),
            "resistance": r.get("Main Objection", "-"),
            "drop_off": r.get("Why It May Not Convert", "-"),
            "winning": r.get("What To Say Next", "-"),
            "rec_link": str(r.get("Recording Link", "")).strip(),
        })
    log.info(f"Predictions: {len(touches)} pending touches loaded.")
    return touches


def group_touches_by_phone(all_touches):
    """Phone pe group + dedup (same rec_link do baar aa sakta hai jab pending
    call baad mein Master mein resolve ho jaati hai -- tab 'analyzed' wali
    rakho, 'pending' hata do). Har group chronological sort hota hai."""
    by_phone = {}
    for t in all_touches:
        by_phone.setdefault(t["phone"], []).append(t)

    grouped = {}
    for phone, touches in by_phone.items():
        # dedup by rec_link -> analyzed ko pending pe preference
        best = {}
        no_link = []
        for t in touches:
            link = t.get("rec_link", "")
            if not link:
                no_link.append(t)
                continue
            prev = best.get(link)
            if prev is None or (prev["source"] == "pending" and t["source"] == "analyzed"):
                best[link] = t
        merged = list(best.values()) + no_link
        # chronological: date wali pehle (asc), bina-date wali aakhir mein
        merged.sort(key=lambda t: (parse_date(t["date"]) or datetime.max, t["source"]))
        grouped[phone] = merged
    return grouped


# ==============================================================================
# TIMELINE + STATUS
# ==============================================================================

def build_timeline_text(touches):
    """Insaani-padhne-layak chronological timeline string."""
    parts = []
    for i, t in enumerate(touches, start=1):
        date = str(t.get("date", "-")).strip() or "-"
        parts.append(
            f"{i}) {date} · {t.get('counsellor', '-')} · [{t.get('status', '-')}]: "
            f"{short(t.get('description', '-'))}"
        )
    return "  ||  ".join(parts)


def derive_current_status(touches):
    """Poore journey ka aakhri status: converted / not converted / in progress."""
    statuses = [str(t.get("status", "")) for t in touches]
    if any("Converted (Yes)" in s for s in statuses):
        return "Converted"
    has_pending = any(t.get("source") == "pending" for t in touches)
    has_not_conv = any(s.strip() == "Not Converted" for s in statuses)
    if has_pending:
        return "In Progress (follow-up pending)"
    if has_not_conv:
        return "Not Converted"
    return "In Progress"


# ==============================================================================
# AI SYNTHESIS  (sirf multi-touch journeys pe, cached)
# ==============================================================================

def synthesize_journey(ai_client, phone, student_name, touches):
    """Ordered calls -> ek JSON journey summary. Sirf >=2 touches pe call hota hai."""
    call_blocks = []
    for i, t in enumerate(touches, start=1):
        call_blocks.append(
            f"CALL {i} (date: {t.get('date', '-')}, counsellor: {t.get('counsellor', '-')}, "
            f"status: {t.get('status', '-')}):\n"
            f"  What happened: {short(t.get('description', '-'), 500)}\n"
            f"  Resistance/objection: {short(t.get('resistance', '-'), 160)}\n"
            f"  Drop-off / why-not: {short(t.get('drop_off', '-'), 160)}\n"
            f"  What worked / said: {short(t.get('winning', '-'), 160)}"
        )
    calls_text = "\n\n".join(call_blocks)

    prompt = f"""
You are a sales performance coach at an educational institution. Below are ALL
the calls (in chronological order) that happened with ONE prospective student
'{student_name}' (phone ending {phone[-4:]}) across multiple follow-ups.

{calls_text}

Read them as ONE continuous story (first call -> follow-up -> next follow-up)
and understand how the relationship evolved over time.

FACTUAL GUARDRAIL (don't force this in): Coaching is mainly OFFLINE; an online
course is also given along with it (online classes run); ONLY recorded lectures of
the OFFLINE classes are not provided. Use only to avoid false claims. Do NOT
proactively mention online/offline/recordings -- base next_best_action only on what
actually happened in this student's calls.

Then return ONLY valid JSON, no markdown, starting with {{ and ending with }}:

{{
  "journey_story": "4-6 plain-language sentences telling the WHOLE story across all the calls in order: how it started, what changed call by call, and where it stands now. Reference the calls in sequence. Simple, clear English only.",
  "trajectory": "ONE word/phrase describing momentum: 'Warming' (student getting more interested), 'Cooling' (losing interest), 'Flat' (no movement), 'Converted', or 'Lost'.",
  "whats_changing": "1-2 short lines: what actually changed between the calls -- did the objection shift, did interest go up/down, what moved the needle (or what stalled it).",
  "next_best_action": "2-3 short simple lines in plain English (no jargon): given the WHOLE journey so far, exactly what the counsellor should do/say on the next follow-up to convert this specific student."
}}
"""
    try:
        response = ai_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=[prompt],
            config=types.GenerateContentConfig(labels={"app": "counsellors-ai"},response_mime_type="application/json", temperature=0.3),
        )
        text = (response.text or "").strip()
        text = re.sub(r"^```(json)?", "", text).strip()
        text = re.sub(r"```$", "", text).strip()
        data = json.loads(text)
        return {
            "journey_story": _cell(data.get("journey_story", "-")),
            "trajectory": _cell(data.get("trajectory", "-")),
            "whats_changing": _cell(data.get("whats_changing", "-")),
            "next_best_action": _cell(data.get("next_best_action", "-")),
        }
    except Exception as e:
        log.warning(f"Journey synthesis failed for {phone}: {e}")
        return None


def single_call_summary(touches):
    """Single-call student ki 'story' -- koi AI call nahi, seedha us call se."""
    t = touches[0]
    status = str(t.get("status", ""))
    if "Converted (Yes)" in status:
        traj = "Converted"
    elif t.get("source") == "pending":
        traj = "Single call (follow-up pending)"
    else:
        traj = "Single call"
    return {
        "journey_story": _cell(t.get("description", "-")),
        "trajectory": traj,
        "whats_changing": "-",
        "next_best_action": _cell(t.get("winning", "-")),
    }


# ==============================================================================
# MAIN
# ==============================================================================

def main():
    start_time = time.time()
    log.info("=" * 70)
    log.info("STUDENT JOURNEY BUILD STARTED")
    log.info("=" * 70)

    g_client, ai_client = init_services()
    source_ss = g_client.open_by_key(SOURCE_SPREADSHEET_ID)

    all_touches = load_master_touches(source_ss) + load_pending_touches(source_ss)
    if not all_touches:
        log.warning("No touches found (Master + Predictions empty). Nothing to build.")
        return

    grouped = group_touches_by_phone(all_touches)
    multi = {p: t for p, t in grouped.items() if len(t) >= 2}
    log.info(f"{len(grouped)} unique students | {len(multi)} multi-touch (>=2 recordings).")

    cache = _load_json_cache(JOURNEY_CACHE_PATH)
    if cache.get("_v") != JOURNEY_CACHE_VERSION:
        cache = {"_v": JOURNEY_CACHE_VERSION}

    rows = []
    ai_done = 0
    ai_capped = 0

    for phone, touches in grouped.items():
        student_name = pick_student_name(touches)
        counsellors = sorted({t.get("counsellor", "-") for t in touches if t.get("counsellor")})
        rec_links = [t.get("rec_link", "") for t in touches if t.get("rec_link")]
        dates = [parse_date(t["date"]) for t in touches]
        dates = [d for d in dates if d]
        first_date = min(dates).strftime("%Y-%m-%d") if dates else "-"
        last_date = max(dates).strftime("%Y-%m-%d") if dates else "-"
        current_status = derive_current_status(touches)
        timeline = build_timeline_text(touches)

        if len(touches) >= 2:
            # signature: is number pe kaunsi calls hain (sorted rec_links).
            # Nayi recording aane pe signature badlega -> story dobara banegi.
            sig = "|".join(sorted(rec_links)) + f"#{len(touches)}"
            cached = cache.get(phone)
            if cached and cached.get("sig") == sig and cached.get("ai"):
                ai = cached["ai"]
            elif ai_done >= MAX_AI_JOURNEYS_PER_RUN:
                ai_capped += 1
                # cap hit -> agli run tak single-call jaisa fallback (timeline to
                # hai hi), silent truncation nahi -- neeche log karenge.
                ai = cached.get("ai") if cached else single_call_summary(touches)
            else:
                ai = synthesize_journey(ai_client, phone, student_name, touches)
                if ai is None:
                    ai = single_call_summary(touches)
                else:
                    cache[phone] = {"sig": sig, "ai": ai}
                    ai_done += 1
                    if ai_done % 20 == 0:
                        _save_json_cache(JOURNEY_CACHE_PATH, cache)
        else:
            ai = single_call_summary(touches)

        rows.append({
            "sort_key": (len(touches), max(dates) if dates else datetime.min),
            "values": [
                phone, student_name, ", ".join(counsellors), len(touches),
                first_date, last_date, current_status, ai["trajectory"],
                ai["journey_story"], ai["whats_changing"], ai["next_best_action"],
                timeline, " | ".join(rec_links),
                datetime.now().strftime("%Y-%m-%d %H:%M"),
            ],
        })

    # prune cache -> sirf abhi ke multi-touch phones rakho
    cache = {p: v for p, v in cache.items()
             if p == "_v" or p in multi}
    cache["_v"] = JOURNEY_CACHE_VERSION
    _save_json_cache(JOURNEY_CACHE_PATH, cache)

    # sort: multi-touch pehle, phir latest activity upar
    rows.sort(key=lambda r: r["sort_key"], reverse=True)
    out_rows = [[_cell(v) for v in r["values"]] for r in rows]

    ws = ensure_tab_exists(source_ss, JOURNEY_TAB, JOURNEY_HEADERS)
    ws.clear()
    ws.append_row(JOURNEY_HEADERS)
    if out_rows:
        ws.append_rows(out_rows)

    if ai_capped:
        log.warning(f"AI journey cap ({MAX_AI_JOURNEYS_PER_RUN}) hit -- {ai_capped} "
                    f"multi-touch journeys not (re)generated this run; they will "
                    f"build on the next run. Raise MAX_AI_JOURNEYS_PER_RUN to do more.")

    elapsed = time.time() - start_time
    log.info("=" * 70)
    log.info(f"STUDENT JOURNEY BUILD COMPLETE in {elapsed/60:.1f} min | "
             f"{len(out_rows)} students written to '{JOURNEY_TAB}' (Sheet 1) | "
             f"{ai_done} journeys AI-synthesized this run, rest cached/single-call.")
    log.info(f"Sheet: {source_ss.url}")
    log.info("=" * 70)


if __name__ == "__main__":
    main()