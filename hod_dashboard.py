"""
================================================================================
 PARAKH  --  live counsellor-call intelligence portal
================================================================================
NEW, NON-INVASIVE. Reads pipeline_state.db ONLY (the local analysis cache the
pipeline already fills). It writes NOTHING to Google Sheets, makes NO AI calls,
and does not touch any existing script or tab. Safe to run any time.

    python hod_dashboard.py            # build parakh.html
    python hod_dashboard.py --open     # build and open in the browser

WHAT IT PRODUCES
  parakh.html  --  one self-contained portal (no internet needed):
    * Home        one block per exam category (Government Exam Wallah today).
                  Multi-category ready: add an entry to CATEGORIES below.
    * Per category:
        Overview       team conversion, leaderboard, trend, score health
        Counsellors    one rich card per counsellor: standing, scores, the
                       mistakes costing conversions, what is working, the exact
                       coaching + Hinglish huddle script, calls to review
        Is it working? the HOD view: is each counsellor's top mistake shrinking,
                       and is conversion actually moving, over honest windows

HOW THE NUMBERS STAY HONEST
  * 15-DAY BUFFER. A call's result is only final 15 days after the call. Calls
    newer than that which have not joined yet are shown as "awaiting result",
    NOT counted as losses, so recent conversion is not understated.
  * DEMO IS A NORMAL STEP. Sending a student to a demo is never called a mistake
    by itself. It is only flagged when a clearly ready (high-intent) student was
    let go to a demo with no commitment locked.
================================================================================
"""

import os
import sys
import json
import sqlite3
import webbrowser
from statistics import mean
from collections import Counter, defaultdict
from datetime import datetime, timedelta

try:
    from counsellor_names import canonical_name
except Exception:
    def canonical_name(x):
        return str(x).strip()

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(SCRIPT_DIR, "pipeline_state.db")
OUT_PATH = os.path.join(SCRIPT_DIR, "parakh.html")

BRAND = "Parakh"
BRAND_TAGLINE = "Every call, measured. Every counsellor, coached."

# --- categories -----------------------------------------------------------------
# To run Parakh for another coaching brand, copy its folder's pipeline_state.db
# and add an entry here. Each block on the Home page is one category.
CATEGORIES = [
    {"id": "gew", "name": "Government Exam Wallah", "short": "GEW",
     "business": "Offline coaching for SSC, Banking, Railways & similar govt exams",
     "db": DB_PATH},
]

# row_meta_json column order (== intelligence_engine.MASTER_HEADERS)
COL = {
    "counsellor": 0, "file": 1, "rec_link": 2, "call_date": 3, "phone": 4,
    "student": 5, "conversion_tag": 6, "joining_date": 7, "student_persona": 8,
    "core_resistance": 9, "admission_attribution": 10, "winning_strike": 11,
    "drop_off_leakage": 12, "objection_score": 13, "closing_score": 14,
    "pitch_score": 15, "next_action": 16, "huddle_script": 17, "ai_status": 18,
    "call_description": 19,
}

MATURITY_DAYS = 15                  # a call's result is final only after this many days
MIN_CALLS_FOR_STANDING = 8          # fewer MATURE calls -> no rank, early read
STANDING_MARGIN = 5.0               # +-5 per 100 calls around team avg = "in line"
RECENT_DAYS = 60                    # "recent" vs "earlier" split for movement
MIN_LOST_SIDE = 8                   # min confirmed-lost calls per side to judge movement

# ------------------------------------------------------------------ mistake logic
# The counsellor-side mistake that cost a conversion. Checked in order; the first
# theme whose keywords appear wins. Demo is handled separately (see mistake_of).
MISTAKE_THEMES = [
    ("Accepted a vague brush-off ('I'll think about it')",
     ["think and let", "think about it", "let you know", "i'll decide", "will decide later",
      "decide later", "non-committal", "noncommittal", "accepted this deferral",
      "accepted the deferral", "accepted this", "readily agreed", "passively accepted",
      "passively", "without attempting", "did not attempt", "failure to secure",
      "secure a commitment", "no firm commitment", "no commitment", "released all the buying",
      "closing pressure", "lack of clos", "lacked clos", "weak clos", "soft close",
      "too soft", "did not push", "didn't push", "let the student go", "did not secure",
      "hold the frame", "lost the moment", "allowed the conversation to pivot",
      "i will try to come", "no token", "without securing", "failed to close", "no next step"]),
    ("Didn't handle the 'talk to family' deferral",
     ["talk to my parents", "parents first", "talk to parents", "family issues",
      "go home and", "discuss with family", "family approval", "ask at home",
      "consult", "parental", "with my family"]),
    ("Couldn't solve the batch-timing clash",
     ["batch timing", "batch time", "scheduling conflict", "schedule conflict",
      "timing conflict", "no viable alternative", "available slot", "slots",
      "conflicted with", "timing was found", "morning batch", "evening batch",
      "work schedule", "timing clash", "unavailable"]),
    ("Objection left unanswered",
     ["objection", "concern", "unanswered", "dismiss", "ignored the", "did not address",
      "didn't address", "left the doubt", "unresolved", "could not answer",
      "failed to clarify", "incorrect information", "wrong information", "misinformation"]),
    ("Fee not made concrete / sticker shock",
     ["fee", "price", "cost", "budget", "afford", "expensive", "too costly",
      "emi", "instalment", "installment", "sticker", "discount expired"]),
    ("Feature dump / one-way pitch",
     ["feature dump", "one-way", "monologue", "read out", "over-explain",
      "too much information", "information overload", "listed every", "lengthy pitch",
      "overloaded", "too long"]),
    ("No urgency created",
     ["no urgency", "lacked urgency", "without urgency", "no deadline", "no scarcity",
      "did not create urgency"]),
    ("Weak discovery - pitched too early",
     ["without asking", "did not ask about", "no discovery", "skipped discovery",
      "jumped to the pitch", "pitched too early", "without qualifying",
      "did not understand the need", "assumed"]),
]

# Demo is a normal, encouraged step in GEW. It is a mistake ONLY when a ready
# (high-intent) student was let go to the demo with no commitment locked.
DEMO_KEYS = ["demo", "mock test", "free mock", "free event", "sample class", "trial class"]
NO_COMMIT_KEYS = ["then decide", "and then decide", "will decide", "after the demo",
                  "without securing", "no commitment", "without any commitment",
                  "without locking", "before committing", "without a commitment",
                  "no token", "did not secure", "without securing a"]
DEMO_MISTAKE = "Ready student sent to demo with no commitment locked"

# Student-side resistance (why the student hesitated). From core_resistance.
RESISTANCE_THEMES = [
    ("Wants a demo / try-before-buy", ["demo", "mock", "try-before", "trial", "sample class"]),
    ("Fee / budget", ["fee", "budget", "afford", "price", "cost", "expensive", "money", "emi", "instalment", "installment"]),
    ("Family approval pending", ["family", "parent", "father", "mother", "approval", "home"]),
    ("Timing / schedule clash", ["timing", "schedule", "clash", "job", "college", "office", "batch time"]),
    ("Distance / accommodation", ["distance", "far", "travel", "hostel", "accommodation", "stay", "location"]),
    ("Comparing with other coaching", ["compar", "other coaching", "competitor", "another institute", "elsewhere"]),
    ("Trust / credibility doubt", ["trust", "credibility", "doubt", "genuine", "scam", "confidence", "unsure about the institute"]),
    ("Just exploring / not decided", ["explor", "first time", "not decided", "undecided", "thinking", "early stage"]),
]


def high_intent(c):
    return "high" in (c["intent"] or "").lower()


# Unanswered / ringing / voicemail recordings are not real counselling calls. The
# AI flags them clearly. Dropping them keeps junk out of "what's working" and keeps
# unanswered attempts from counting as lost conversions. Strict phrases only, so a
# genuine inquiry that merely mentions "answer" or "ringing" is never dropped.
NON_CALL_SIGNS = [
    "not a sales conversation", "was not answered", "not answered by",
    "only of a phone ringing", "audio consists only", "audio captures a call connecting",
    "no conversation took place", "no actual conversation", "went to voicemail",
    "call went unanswered", "did not pick up", "call was not connected",
    "no sales conversation", "the call was not", "did not connect",
    "recording consists solely", "recording consists entirely", "caller tune",
]


def is_non_call(c):
    t = (c["desc"] + " " + c["winning"] + " " + c["leakage"]).lower()
    return any(s in t for s in NON_CALL_SIGNS)


def classify(text, themes):
    t = (text or "").lower()
    for label, keys in themes:
        if any(k in t for k in keys):
            return label
    return None


def mistake_of(call):
    """The counsellor-side mistake on a lost call, intent-aware so a normal demo
    referral is never blamed. Returns a label or None."""
    t = (call["leakage"] or "").lower()
    lab = classify(t, MISTAKE_THEMES)
    if lab:
        return lab
    # pure demo case: only a mistake if the student was ready AND nothing was locked
    if any(k in t for k in DEMO_KEYS) and high_intent(call) and any(k in t for k in NO_COMMIT_KEYS):
        return DEMO_MISTAKE
    return None


def top_mistakes(calls, top=3):
    cnt = Counter()
    for c in calls:
        lab = mistake_of(c)
        if lab:
            cnt[lab] += 1
    n = len(calls) or 1
    return [{"label": l, "count": k, "share": round(100 * k / n)} for l, k in cnt.most_common(top)]


def top_themes(calls, field, themes, top=3):
    cnt = Counter()
    for c in calls:
        lab = classify(c[field], themes)
        if lab:
            cnt[lab] += 1
    n = len(calls) or 1
    return [{"label": l, "count": k, "share": round(100 * k / n)} for l, k in cnt.most_common(top)]


# --------------------------------------------------------------------- loading
def _f(v):
    try:
        return float(str(v).strip())
    except Exception:
        return None


def is_converted(tag):
    t = (tag or "").strip().lower()
    return t.startswith("converted") or "(yes)" in t


def parse_date(s):
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except Exception:
            continue
    return None


def load_calls(db_path):
    con = sqlite3.connect(db_path)
    cur = con.cursor()
    rows = []
    for (rm,) in cur.execute(
        "select row_meta_json from file_status "
        "where status='COMPLETED' and row_meta_json is not null"
    ):
        try:
            m = json.loads(rm)
        except Exception:
            continue
        if not isinstance(m, list) or len(m) < 20:
            continue
        d = parse_date(m[COL["call_date"]])
        if d is None:
            continue
        rows.append({
            "counsellor": canonical_name(m[COL["counsellor"]]),
            "date": d,
            "rec_link": str(m[COL["rec_link"]] or ""),
            "converted": is_converted(m[COL["conversion_tag"]]),
            "intent": str(m[COL["admission_attribution"]] or ""),
            "resistance": str(m[COL["core_resistance"]] or ""),
            "winning": str(m[COL["winning_strike"]] or ""),
            "leakage": str(m[COL["drop_off_leakage"]] or ""),
            "obj": _f(m[COL["objection_score"]]),
            "close": _f(m[COL["closing_score"]]),
            "pitch": _f(m[COL["pitch_score"]]),
            "next_action": str(m[COL["next_action"]] or ""),
            "huddle": str(m[COL["huddle_script"]] or ""),
            "desc": str(m[COL["call_description"]] or ""),
            "persona": str(m[COL["student_persona"]] or ""),
        })
    con.close()
    return rows


# ------------------------------------------------------------------- aggregation
def pct(num, den):
    return round(100.0 * num / den, 1) if den else 0.0


def avg(vals):
    vals = [v for v in vals if v is not None]
    return round(mean(vals), 2) if vals else None


def month_key(d):
    return f"{d.year}-{d.month:02d}"


def build_category(cat):
    calls = load_calls(cat["db"])
    if not calls:
        return None
    non_calls = sum(1 for c in calls if is_non_call(c))
    calls = [c for c in calls if not is_non_call(c)]   # drop unanswered/ringing recordings
    if not calls:
        return None
    data_asof = max(c["date"] for c in calls)
    start = min(c["date"] for c in calls)

    # 15-day buffer (window-maturity method): a call counts only once its full
    # 15-day window has closed. Using "converted OR 15 days old" would bias the
    # latest weeks upward, because a conversion matures instantly while a loss
    # needs 15 days -- the exact trap that makes "last 15 days" look ~55% vs a
    # true ~23%. So maturity is purely time-based; newer calls are "awaiting".
    for c in calls:
        c["mature"] = (data_asof - c["date"]).days >= MATURITY_DAYS
    mature = [c for c in calls if c["mature"]]
    awaiting = [c for c in calls if not c["mature"]]

    team_calls = len(mature)
    team_conv = sum(c["converted"] for c in mature)
    team_rate = pct(team_conv, team_calls)

    # team monthly conversion trend (mature calls only, months with enough calls)
    bymonth = defaultdict(list)
    for c in mature:
        bymonth[month_key(c["date"])].append(c)
    team_trend = [{"month": m, "rate": pct(sum(x["converted"] for x in g), len(g)), "calls": len(g)}
                  for m, g in sorted(bymonth.items()) if len(g) >= 10]

    bycoun = defaultdict(list)
    for c in calls:
        bycoun[c["counsellor"]].append(c)

    counsellors = []
    for name, cc in bycoun.items():
        mat = [x for x in cc if x["mature"]]
        n = len(mat)
        conv = sum(x["converted"] for x in mat)
        rate = pct(conv, n)
        awaiting_n = len(cc) - n
        standing = "Too few calls"
        if n >= MIN_CALLS_FOR_STANDING:
            if rate >= team_rate + STANDING_MARGIN:
                standing = "Above team"
            elif rate <= team_rate - STANDING_MARGIN:
                standing = "Below team"
            else:
                standing = "In line"

        recent = [x for x in mat if (data_asof - x["date"]).days <= RECENT_DAYS]
        earlier = [x for x in mat if RECENT_DAYS < (data_asof - x["date"]).days <= 2 * RECENT_DAYS]
        trend = "Steady"
        if len(recent) >= 5 and len(earlier) >= 5:
            rr = pct(sum(x["converted"] for x in recent), len(recent))
            er = pct(sum(x["converted"] for x in earlier), len(earlier))
            if rr >= er + 7:
                trend = "Improving"
            elif rr <= er - 7:
                trend = "Dropping"
        elif len(recent) < 5:
            trend = "Too few recent calls"

        lost = [x for x in mat if not x["converted"]]       # confirmed losses only
        mistakes_list = top_mistakes(lost or mat, top=3)
        lost_top = mistakes_list[0]["label"] if mistakes_list else None

        def real_leak(x):
            t = (x["leakage"] or "").strip().lower()
            return len(t) > 15 and not t.startswith("none")

        lost_ready = [x for x in lost if high_intent(x) and real_leak(x)]
        lost_any = [x for x in lost if real_leak(x)]
        review_pool = sorted(lost_ready or lost_any, key=lambda x: x["date"], reverse=True)
        review = []
        for x in review_pool:
            if not x["rec_link"].startswith("http"):
                continue
            review.append({
                "date": x["date"].isoformat(), "link": x["rec_link"],
                "leakage": x["leakage"], "next_action": x["next_action"],
                "huddle": x["huddle"], "persona": x["persona"],
                "close": x["close"], "pitch": x["pitch"],
            })
            if len(review) >= 4:
                break

        winning = Counter()
        for x in cc:
            w = x["winning"].strip()
            for cut in (" However", " However,", " But ", " Although", " but the"):
                if cut in w:
                    w = w.split(cut)[0].strip()
            if w and not w.lower().startswith("none") and w != "-" and len(w) > 8:
                winning[w] += 1

        cmon = defaultdict(list)
        for x in mat:
            cmon[month_key(x["date"])].append(x)
        monthly = []
        for m in sorted(cmon):
            g = cmon[m]
            tm = top_mistakes([x for x in g if not x["converted"]], top=1)
            monthly.append({
                "month": m, "calls": len(g),
                "rate": pct(sum(y["converted"] for y in g), len(g)),
                "close": avg([y["close"] for y in g]),
                "pitch": avg([y["pitch"] for y in g]),
                "obj": avg([y["obj"] for y in g]),
                "top_mistake": tm[0]["label"] if tm else "-",
            })

        # Is the top mistake shrinking? Honest: fixed 60-day windows, mistake share
        # among confirmed-lost calls, only judged with enough lost calls each side.
        mistake_shift = None
        lost_recent = [x for x in recent if not x["converted"]]
        lost_earlier = [x for x in earlier if not x["converted"]]
        if lost_top and len(lost_recent) >= MIN_LOST_SIDE and len(lost_earlier) >= MIN_LOST_SIDE:
            def mshare(group):
                return round(100 * sum(1 for y in group if mistake_of(y) == lost_top) / len(group))
            f_share, t_share = mshare(lost_earlier), mshare(lost_recent)
            conv_e = pct(sum(x["converted"] for x in earlier), len(earlier))
            conv_r = pct(sum(x["converted"] for x in recent), len(recent))
            mistake_shift = {"mistake": lost_top, "from_month": "earlier 60d", "to_month": "recent 60d",
                             "from": f_share, "to": t_share, "conv_from": conv_e, "conv_to": conv_r,
                             "direction": "down" if t_share <= f_share - 8 else
                                          ("up" if t_share >= f_share + 8 else "flat")}

        counsellors.append({
            "name": name, "calls": n, "conv": conv, "rate": rate, "awaiting": awaiting_n,
            "standing": standing, "trend": trend,
            "obj": avg([x["obj"] for x in mat]), "close": avg([x["close"] for x in mat]),
            "pitch": avg([x["pitch"] for x in mat]),
            "mistakes": mistakes_list,
            "resistance": top_themes(cc, "resistance", RESISTANCE_THEMES, top=3),
            "winning": [{"text": w, "count": k} for w, k in winning.most_common(2)],
            "review": review, "monthly": monthly, "mistake_shift": mistake_shift,
            "lost": len(lost),
        })

    counsellors.sort(key=lambda c: (c["standing"] != "Below team", -c["calls"]))
    tracked = [c for c in counsellors if c["mistake_shift"]]

    return {
        "id": cat["id"], "name": cat["name"], "short": cat["short"], "business": cat["business"],
        "range": {"start": start.isoformat(), "end": data_asof.isoformat()},
        "team": {"calls": team_calls, "conv": team_conv, "rate": team_rate,
                 "counsellors": len(counsellors), "awaiting": len(awaiting),
                 "obj": avg([c["obj"] for c in mature]),
                 "close": avg([c["close"] for c in mature]),
                 "pitch": avg([c["pitch"] for c in mature]),
                 "above": sum(1 for c in counsellors if c["standing"] == "Above team"),
                 "below": sum(1 for c in counsellors if c["standing"] == "Below team")},
        "team_trend": team_trend,
        "justify": {"tracked": len(tracked),
                    "improving": sum(1 for c in tracked if c["mistake_shift"]["direction"] == "down"),
                    "worse": sum(1 for c in tracked if c["mistake_shift"]["direction"] == "up")},
        "counsellors": counsellors,
    }


def build():
    cats = []
    for cat in CATEGORIES:
        try:
            d = build_category(cat)
            if d:
                cats.append(d)
        except Exception as e:
            print(f"  ! category {cat['id']} failed: {e}")
    return {"brand": BRAND, "tagline": BRAND_TAGLINE,
            "generated": datetime.now().strftime("%Y-%m-%d %H:%M"), "categories": cats}


# ----------------------------------------------------------------------- render
def render(data):
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return HTML_TEMPLATE.replace("/*__DATA__*/", payload)


def main():
    data = build()
    if not data["categories"]:
        print("No analysed calls found.")
        sys.exit(1)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        f.write(render(data))
    print(f"Wrote {OUT_PATH}")
    for c in data["categories"]:
        t = c["team"]
        print(f"  [{c['short']}] {t['counsellors']} counsellors, {t['calls']} mature calls, "
              f"{t['rate']}% conversion, {t['awaiting']} awaiting result "
              f"({c['range']['start']} -> {c['range']['end']})")
    if "--open" in sys.argv:
        webbrowser.open("file:///" + OUT_PATH.replace("\\", "/"))


from hod_dashboard_template import HTML_TEMPLATE  # noqa: E402

if __name__ == "__main__":
    main()
