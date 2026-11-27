"""
================================================================================
 CALL SIGNALS  --  BLIND behavioural signals (no outcome leakage)
================================================================================
YEH KYUN BANA (asli problem jo isse theek hoti hai):

intelligence_engine.py Gemini ko call sunane se PEHLE bata deta hai ki yeh call
convert hui ya nahi ("map it against the known database status"). Isliye uske
diye scores answer dekh kar bhare hote hain -- real data pe measure kiya:

    closing_skill_score:  Converted avg 8.18  vs  Not-Converted avg 4.42
    (Cohen's d = 1.68 -- itna gap asli skill se nahi aata, answer pata hone se aata hai)

Model unhi scores pe train hota tha -> test me 85% accuracy / 0.92 AUC dikhti
thi, PAR live pending calls blind analyze hoti hain jahan ye scores lagbhag
CONSTANT aa jaate hain (p10 = p90 = 7.5 / 7.0 / 7.2). Matlab live me teen sabse
bade features ki koi value hi nahi bachti. Nateeja: prediction_log ki 1754
resolved predictions pe real-world accuracy sirf 49% (hamesha "No" kehne se
74.9% aata) aur "Yes" bolne pe precision 25.8% = base rate 25.1% = ZERO
information.

ISKA FIX: model ko AI ke *opinion scores* ki jagah call ke **objective
behavioural facts** pe train karo -- aur wo facts DONO taraf (labeled Master
calls aur live pending calls) EK HI tareeke se, outcome BATAYE BINA nikaalo.

Yeh module wahi karta hai:
  - input   : sirf `call_description` (call ka factual summary)
  - masking : description me se outcome batane wale words/vaakya hata dete hain
              (converted / enrolled / took admission / did not join ...) taaki
              AI ko galti se jawab pata na chal jaaye
  - output  : ~17 haan/naa signals + 2 category signals (neeche SIGNAL_SPECS)
  - cache   : call_signals_cache.json -- key = masked-text ka hash. Ek hi text
              dobara AI ko nahi jaata, aur train/serve dono ke liye BILKUL ek
              hi pipeline chalti hai -> skew apne aap khatam.

Yeh signals sirf model ke liye nahi -- insights ke liye bhi hain: "parent saath
tha to conversion X%, nahi tha to Y%" jaisi baat asli data se nikalti hai aur
counsellor use kal se follow kar sakta hai.

Koi existing tab / script isse chhuti nahi -- yeh sirf naya helper module hai.
================================================================================
"""

import project_config as _cfg
import os
import re
import json
import time
import hashlib
import logging

from google.genai import types

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SIGNAL_CACHE_PATH = os.path.join(SCRIPT_DIR, "call_signals_cache.json")

# Cache version -- signal list ya prompt badle to isko bump karo (purani cache
# apne aap discard ho jaayegi aur sab dobara nikalega).
SIGNAL_VERSION = "v1"

GEMINI_MODEL = _cfg.GEMINI_MODEL  # set in project_config.py
BATCH_SIZE = 10                     # ek AI call me itni descriptions
MAX_RETRIES = 3
BASE_BACKOFF = 4
MAX_OUTPUT_TOKENS = 8192

# gemini-2.5-flash by default "sochta" hai (thinking). Yahan measure kiya:
# ek 12-call batch me output 2934 tokens tha par THINKING 7573 tokens -- yani
# ढाई गुना. Isse do dikkat hoti thi:
#   (1) budget khatam hone pe JSON aadha aata tha -> batch parse fail -> pehle
#       test me 600 me se sirf 360 calls ke signals bane;
#   (2) faltu cost + slow.
# Yeh kaam mechanical fact-extraction hai, isme sochne ki zaroorat nahi -->
# thinking OFF. Saath me strict response_schema, taaki JSON hamesha valid aaye.
THINKING_BUDGET = 0

log = logging.getLogger("call_signals")


# ==============================================================================
# SIGNAL DEFINITIONS
# ==============================================================================
# (key, AI ke liye sawaal)  -- sab TRUE/FALSE.
# Jaan-boojh kar sirf aise facts liye hain jo:
#   (a) call ke DAURAN hui baat se pata chalte hain (outcome se nahi), aur
#   (b) counsellor unpe kal se kuch KAR sakta hai (actionable).
SIGNAL_SPECS = [
    ("decision_maker_present",
     "Did a parent / guardian / spouse / any other decision-maker take part in this call (not just the student)?"),
    ("student_visited_centre",
     "Did the student physically come to the centre / office for this conversation (walk-in or in-person visit)?"),
    ("demo_or_trial_step",
     "Was a demo class, trial class, mock test or free session offered, scheduled, attended or discussed?"),
    ("concrete_next_step_agreed",
     "Was a SPECIFIC next step agreed with a specific day/time or action (e.g. 'will come Monday', 'demo tomorrow 10am', 'will pay token today')? Vague 'will think about it' or 'will let you know' is NOT a concrete next step."),
    ("counsellor_owns_next_step",
     "Did the COUNSELLOR take responsibility for the next step (counsellor will call/message on a stated day)? If the student was asked to call back or reach out themselves, answer false."),
    ("money_step_discussed",
     "Was a concrete money step discussed: token amount, registration/booking amount, EMI, loan, instalment plan, or actual payment method?"),
    ("urgency_or_offer_used",
     "Did the counsellor use a real urgency lever: discount deadline, fee hike coming, limited seats, batch starting soon, offer valid till a date?"),
    ("fee_concern_raised",
     "Did the student or family raise fee / affordability / budget as a concern?"),
    ("family_approval_pending",
     "Did the conversation end with the decision depending on discussing it with parents / family / husband / someone else?"),
    ("schedule_conflict",
     "Was there a timing clash raised: ongoing exams, college/school schedule, job shift, semester, other classes?"),
    ("distance_or_stay_issue",
     "Was distance, travel, hostel/PG/accommodation or location a problem discussed in the call?"),
    ("competitor_comparison",
     "Did the student mention comparing, checking, or already studying with another coaching institute / competitor?"),
    ("needs_discovery_done",
     "Did the counsellor first ask about the student's own situation (target exam, background, attempts, goal, constraints) BEFORE pitching the course?"),
    ("one_way_feature_dump",
     "Did the counsellor mostly deliver a long one-way list of course features/facilities without the student engaging or being asked anything in between?"),
    ("student_asked_questions",
     "Did the student actively ask their own questions (about syllabus, batch, faculty, fee, results) rather than only listening?"),
    ("objection_left_unaddressed",
     "Was a concern raised by the student left without any real answer before the call ended?"),
    ("specific_batch_or_course_chosen",
     "Was ONE specific course / batch narrowed down and agreed as the right fit for this student (not just several options explained)?"),
]

SIGNAL_KEYS = [k for k, _ in SIGNAL_SPECS]

# Category signals (buckets) -- model me one-hot jaate hain.
CATEGORICAL_SPECS = [
    ("student_intent",
     'How ready did the student sound in THIS call? Exactly one of: "High" (clearly wants to join, only details/logistics left), "Medium" (interested but weighing it), "Low" (just collecting information / not ready)'),
    ("call_stage",
     'What kind of call was this? Exactly one of: "First_Inquiry", "Follow_Up" (already spoken before), "Post_Demo" (after a demo/trial class), "Other"'),
]
CATEGORICAL_KEYS = [k for k, _ in CATEGORICAL_SPECS]

INTENT_VALUES = {"High", "Medium", "Low"}
STAGE_VALUES = {"First_Inquiry", "Follow_Up", "Post_Demo", "Other"}

# Aam-boli labels (sheet me dikhane ke liye)
SIGNAL_LABELS = {
    "decision_maker_present": "A parent or decision-maker joined the call",
    "student_visited_centre": "Student visited the centre in person",
    "demo_or_trial_step": "A demo or trial class was offered or fixed",
    "concrete_next_step_agreed": "A fixed next step was agreed (day and time)",
    "counsellor_owns_next_step": "Counsellor took charge of the follow-up",
    "money_step_discussed": "A concrete payment step was discussed (token, EMI)",
    "urgency_or_offer_used": "A real reason to decide now was given (offer, batch date)",
    "fee_concern_raised": "Fee or budget concern",
    "family_approval_pending": "Decision left pending with family",
    "schedule_conflict": "Timing clash with exams, college or job",
    "distance_or_stay_issue": "Distance or accommodation problem",
    "competitor_comparison": "Student comparing with another coaching",
    "needs_discovery_done": "Counsellor understood the student's needs before pitching",
    "one_way_feature_dump": "Counsellor read out features without engaging the student",
    "student_asked_questions": "Student asked their own questions",
    "objection_left_unaddressed": "Call ended with a concern left unanswered",
    "specific_batch_or_course_chosen": "One specific batch or course was agreed",
    "student_intent": "Student intent",
    "call_stage": "Call stage",
}

# Counsellor ke control me kya hai -- fair insights ke liye. "student" wale
# reasons ke liye counsellor ko blame karna galat hai; "process" wale wo cheezein
# hain jo counsellor kal se badal sakta hai.
COUNSELLOR_CONTROLLABLE = {
    "concrete_next_step_agreed", "counsellor_owns_next_step", "money_step_discussed",
    "urgency_or_offer_used", "needs_discovery_done", "one_way_feature_dump",
    "objection_left_unaddressed", "specific_batch_or_course_chosen",
    "demo_or_trial_step",
}
STUDENT_SIDE = {
    "fee_concern_raised", "family_approval_pending", "schedule_conflict",
    "distance_or_stay_issue", "competitor_comparison",
}


# ==============================================================================
# OUTCOME MASKING  (leakage ka darwaza band karna)
# ==============================================================================
# Master ka call_description bhi usi AI call me bana tha jahan outcome pata tha,
# to kabhi-kabhi wo khud outcome bol deta hai ("...leading to their eventual
# conversion", "...ultimately not converting"). Aisa koi bhi VAAKYA hata dete
# hain, taaki blind extractor ko jawab na mile.
#
# Dhyan: "token payment pe raazi hua", "demo schedule hua" jaisi baatein NAHI
# hataate -- wo call ke andar ki asli baat hai aur live calls me bhi milti hai.

_OUTCOME_PATTERNS = [
    r"convert(?:ed|ing|s|sion)?", r"non-?conversion",
    r"enrol(?:l)?(?:ed|ing|ment|lment)?",
    r"admission (?:was |is |got )?(?:taken|confirmed|secured|done|completed)",
    r"took (?:the )?admission", r"secured the admission",
    r"(?:did|does|would)\s*n[o']?t\s+join", r"never joined",
    r"joined the (?:batch|course|institute|centre|center)",
    r"(?:lead|deal|student) was lost", r"lost the (?:lead|deal|sale)",
    r"no admission", r"walked away without",
]
_OUTCOME_RE = re.compile("|".join(_OUTCOME_PATTERNS), re.IGNORECASE)
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def mask_outcome(text):
    """Description me se outcome-batane wale vaakya nikaal deta hai.

    Pehle vaakya-level safai (saaf-suthra), aur agar usse sab kuch ud jaaye to
    word-level masking par gir jaate hain -- taaki text khaali na ho jaaye."""
    t = str(text or "").strip()
    if not t:
        return ""
    sentences = _SENT_SPLIT_RE.split(t)
    kept = [s for s in sentences if not _OUTCOME_RE.search(s)]
    if kept:
        return " ".join(kept).strip()
    return _OUTCOME_RE.sub("[--]", t).strip()


def text_key(text):
    """Cache key = masked text ka hash + version. Ek hi text dobara AI ko nahi
    jaata, aur labeled/pending dono ek hi key share karte hain."""
    masked = mask_outcome(text)
    h = hashlib.sha1(masked.encode("utf-8", "replace")).hexdigest()
    return f"{SIGNAL_VERSION}:{h}", masked


# ==============================================================================
# CACHE
# ==============================================================================

def load_cache(path=SIGNAL_CACHE_PATH):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        log.warning(f"call_signals cache padhi nahi gayi ({e}) -- fresh se shuru.")
        return {}


def save_cache(cache, path=SIGNAL_CACHE_PATH):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        log.warning(f"call_signals cache save nahi hui: {e}")


# ==============================================================================
# EXTRACTION
# ==============================================================================

def _blank_signals():
    d = {k: None for k in SIGNAL_KEYS}
    d["student_intent"] = "Unknown"
    d["call_stage"] = "Other"
    return d


def _build_response_schema():
    """Strict schema -> Gemini structurally sahi JSON hi de sakta hai. Isse
    'markdown me lipta JSON' / 'aadha JSON' wale parse failures khatam."""
    props = {"call": {"type": "INTEGER"}}
    for k in SIGNAL_KEYS:
        props[k] = {"type": "BOOLEAN"}
    props["student_intent"] = {"type": "STRING",
                               "enum": sorted(INTENT_VALUES) + ["Unknown"]}
    props["call_stage"] = {"type": "STRING", "enum": sorted(STAGE_VALUES)}
    return {
        "type": "ARRAY",
        "items": {
            "type": "OBJECT",
            "properties": props,
            "required": ["call"] + SIGNAL_KEYS + ["student_intent", "call_stage"],
        },
    }


RESPONSE_SCHEMA = _build_response_schema()


def _build_prompt(batch):
    """batch = [(idx, masked_text), ...]"""
    q_lines = "\n".join(f'  "{k}": true/false   // {q}' for k, q in SIGNAL_SPECS)
    c_lines = "\n".join(f'  "{k}": "..."   // {q}' for k, q in CATEGORICAL_SPECS)
    calls = "\n\n".join(f"CALL {i}:\n{t}" for i, t in batch)
    return f"""You are reading factual summaries of sales calls at an Indian offline
coaching institute (government-exam coaching). For EACH call summary below,
answer a fixed set of factual questions about WHAT HAPPENED DURING THE CALL.

CRITICAL RULES:
- You do NOT know, and must NOT guess, whether the student finally took
  admission. Do not let any hunch about the final outcome change your answers.
- Answer ONLY from what the summary actually states. If the summary does not
  mention something, answer false (for true/false) -- do NOT assume.
- Be consistent: the same situation must always get the same answer.

{calls}

For every call return one object with exactly these keys:
{{
  "call": <the CALL number>,
{q_lines}
{c_lines}
}}

Return ONLY a valid JSON array of {len(batch)} such objects. No markdown, no
commentary.
"""


def _parse_response(text, batch):
    text = str(text or "").strip()
    text = re.sub(r"^```(?:json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()
    arr = json.loads(text)
    if isinstance(arr, dict):
        arr = arr.get("calls") or arr.get("results") or [arr]

    valid_ids = {i for i, _ in batch}
    out = {}
    for obj in arr:
        if not isinstance(obj, dict):
            continue
        try:
            cid = int(obj.get("call"))
        except (TypeError, ValueError):
            continue
        if cid not in valid_ids:
            continue
        row = _blank_signals()
        for k in SIGNAL_KEYS:
            v = obj.get(k)
            if isinstance(v, bool):
                row[k] = v
            elif isinstance(v, str):
                row[k] = v.strip().lower() in ("true", "yes", "1")
            else:
                row[k] = False
        intent = str(obj.get("student_intent", "")).strip().title()
        row["student_intent"] = intent if intent in INTENT_VALUES else "Unknown"
        stage = str(obj.get("call_stage", "")).strip().replace(" ", "_")
        stage = {"First_inquiry": "First_Inquiry", "Follow_up": "Follow_Up",
                 "Post_demo": "Post_Demo"}.get(stage.capitalize(), stage)
        row["call_stage"] = stage if stage in STAGE_VALUES else "Other"
        out[cid] = row
    return out


def extract_signals(ai_client, texts, cache=None, progress_every=25,
                    save_every=10, cache_path=SIGNAL_CACHE_PATH):
    """texts: {row_id -> call_description}. Returns {row_id -> signal dict}.

    Cache-first: sirf naye (kabhi na dekhe gaye) texts AI ko jaate hain, batches
    me. Bich-bich me cache save hoti hai taaki run ruke to kaam na bache.
    Jo text khaali/chhota hai ya AI fail ho jaaye, uske signals None rehte hain
    (model me unhe missing-safe 0 mila jaata hai, jhooth-moot true/false nahi)."""
    if cache is None:
        cache = load_cache(cache_path)

    resolved, needed = {}, {}
    for rid, txt in texts.items():
        s = str(txt or "").strip()
        if len(s) < 40:                     # itne chhote text se kuch nahi nikalta
            resolved[rid] = _blank_signals()
            continue
        key, masked = text_key(s)
        hit = cache.get(key)
        if isinstance(hit, dict):
            resolved[rid] = hit
        else:
            needed[rid] = (key, masked)

    if not needed:
        log.info(f"Call signals: sab {len(resolved)} calls cache se mil gayin "
                 f"(koi naya AI call nahi).")
        return resolved

    # Ek hi masked text kai rows me ho sakta hai -> unique keys pe hi AI chalao
    by_key = {}
    for rid, (key, masked) in needed.items():
        by_key.setdefault(key, [masked, []])[1].append(rid)
    unique_items = [(key, v[0], v[1]) for key, v in by_key.items()]

    log.info(f"Call signals: {len(resolved)} cached, {len(unique_items)} naye "
             f"texts nikalne hain ({(len(unique_items) + BATCH_SIZE - 1)//BATCH_SIZE} AI calls).")

    done = 0
    failed = 0
    for start in range(0, len(unique_items), BATCH_SIZE):
        chunk = unique_items[start:start + BATCH_SIZE]
        parsed = _extract_chunk(ai_client, chunk)

        for i, (key, _masked, rids) in enumerate(chunk):
            row = parsed.get(i + 1)
            if row is None:
                row = _blank_signals()     # fail -> saaf "pata nahi", jhooth nahi
                failed += 1
            else:
                cache[key] = row           # sirf asli jawab cache karo
            for rid in rids:
                resolved[rid] = row

        done += 1
        if done % save_every == 0:
            save_cache(cache, cache_path)
        if progress_every and done % progress_every == 0:
            log.info(f"  signals: {min(start + BATCH_SIZE, len(unique_items))}"
                     f"/{len(unique_items)} texts done")

    save_cache(cache, cache_path)
    if failed:
        log.warning(f"Call signals: {failed}/{len(unique_items)} texts pe signals "
                    f"nahi nikle -- unhe 'pata nahi' (signals_known=0) rakha hai, "
                    f"jhooth-moot false nahi bhara. Agli run me dobara try honge.")
    return resolved


def _extract_chunk(ai_client, chunk):
    """Ek chunk ke signals nikaalta hai. Fail hone pe chunk ko AADHA kar ke
    dobara try karta hai (recursively) -- ek badi batch me ek gadbad hone se
    poore 10 calls ka data khona nahi chahiye. Returns {1-based index -> row}
    chunk ke hisaab se."""
    batch = [(i + 1, masked) for i, (_, masked, _) in enumerate(chunk)]
    last_reason = None
    for attempt in range(MAX_RETRIES):
        try:
            resp = ai_client.models.generate_content(
                model=GEMINI_MODEL,
                contents=[_build_prompt(batch)],
                config=types.GenerateContentConfig(labels={"app": "counsellors-ai"},
                    response_mime_type="application/json",
                    response_schema=RESPONSE_SCHEMA,
                    max_output_tokens=MAX_OUTPUT_TOKENS,
                    thinking_config=types.ThinkingConfig(thinking_budget=THINKING_BUDGET),
                    temperature=0.0,
                ),
            )
            parsed = _parse_response(resp.text, batch)
            if len(parsed) == len(batch):
                return parsed
            # aadha-adhoora jawab: finish_reason log karo (MAX_TOKENS aksar wajah
            # hoti hai) aur neeche split-retry pe chale jao
            try:
                last_reason = str(resp.candidates[0].finish_reason)
            except Exception:
                last_reason = "unknown"
            if parsed and len(batch) == 1:
                return parsed
            break
        except Exception as e:
            last_reason = str(e)
            if attempt < MAX_RETRIES - 1:
                time.sleep(BASE_BACKOFF * (attempt + 1))

    if len(chunk) == 1:
        log.warning(f"Signal extract fail (1 text): {last_reason}")
        return {}

    mid = len(chunk) // 2
    left = _extract_chunk(ai_client, chunk[:mid])
    right = _extract_chunk(ai_client, chunk[mid:])
    out = dict(left)
    for i, row in right.items():
        out[i + mid] = row
    return out


# ==============================================================================
# MODEL FEATURES
# ==============================================================================

def signals_to_row(sig):
    """Signal dict -> model-ready flat dict. None (pata nahi) ko 0 kar dete hain
    aur saath me ek `signals_known` flag rakhte hain, taaki model 'pata nahi' ko
    'nahi hua' se alag samajh sake."""
    sig = sig or {}
    out = {}
    known = 0
    for k in SIGNAL_KEYS:
        v = sig.get(k)
        out[f"sig_{k}"] = 1.0 if v is True else 0.0
        if v is not None:
            known = 1
    out["signals_known"] = float(known)
    out["student_intent"] = sig.get("student_intent") or "Unknown"
    out["call_stage"] = sig.get("call_stage") or "Other"
    return out


SIGNAL_FEATURE_NUMERIC = [f"sig_{k}" for k in SIGNAL_KEYS] + ["signals_known"]
SIGNAL_FEATURE_CATEGORICAL = list(CATEGORICAL_KEYS)


def pretty_signal(feature_name):
    """Model feature naam -> aam-boli label."""
    base = feature_name[4:] if feature_name.startswith("sig_") else feature_name
    if base in SIGNAL_LABELS:
        return SIGNAL_LABELS[base]
    for key in CATEGORICAL_KEYS:
        if base.startswith(key + "_"):
            return f"{SIGNAL_LABELS.get(key, key)}: {base[len(key) + 1:]}"
    if base == "signals_known":
        return "Call summary was available (data quality)"
    return base
