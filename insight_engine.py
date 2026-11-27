"""
================================================================================
 INSIGHT ENGINE  --  the rules that decide what a counsellor is told to do
================================================================================
Pure logic (no Google, no AI calls) so every rule can be tested.

WHY THIS EXISTS
A coaching tool that tells a counsellor something false loses the counsellor.
The first version handed "Offer a demo class" to a third of the team, but in
our own data calls that mention a demo convert LESS (26 vs 41 in 100 for
students who sounded ready). A command is now issued only when ALL of these hold:

  1. The behaviour really moves conversion in OUR data, in the direction the
     command assumes (checked on every run, so the rules learn as data grows).
  2. The comparison is fair: only calls where the behaviour applies (for
     example discovery questions only on a first call) and only students who
     sounded ready (High / Medium intent), so a counsellor who got weaker leads
     is not blamed for it.
  3. The counsellor is clearly worse than the rest of the team on it (at least
     10 points and statistically clear), on enough calls from the last 30 days.
  4. The command is shown with its evidence ("9 of 14 calls ...") and with
     recordings to listen to, so a manager can check it in a minute.

Commands are written as direct instructions, not suggestions.
================================================================================
"""

import math

import pandas as pd

# --- thresholds ---------------------------------------------------------------
READY_INTENTS = {"High", "Medium"}   # fair comparison: students who sounded ready
MIN_SIDE_FOR_IMPACT = 40             # calls needed with and without a behaviour
MIN_IMPACT = 8.0                     # behaviour must move conversion by 8+ per 100 calls
IMPACT_P_MAX = 0.05                  # and be statistically clear
MIN_APPLICABLE_CALLS = 10            # counsellor needs 10+ applicable calls in the window
MIN_MISSED_CALLS = 5                 # a command needs 5+ missed calls, so two slips never become advice
MIN_GAP_VS_TEAM = 0.10               # 10+ points worse (or better) than the rest of the team
GAP_P_MAX = 0.10                     # and statistically clear
MIN_CALLS_FOR_PROGRESS = 8           # per period, to call a change real
PROGRESS_MIN_CHANGE = 0.10           # 10+ points change
PROGRESS_P_MAX = 0.20
MAX_COMMANDS = 3
MAX_REVIEW_LINKS = 2

ALL_STAGES = ("First_Inquiry", "Follow_Up", "Post_Demo")

# --- behaviours that may become commands ------------------------------------
# sign +1: conversion goes UP when the behaviour happens, so doing it is the
#          command. sign -1: conversion goes DOWN when it happens, so avoiding
#          it is the command.
# "demo_or_trial_step" is deliberately NOT here: calls with a demo discussion
# convert less (the demo is offered to students who are not ready yet), so
# telling anyone to "offer a demo" is wrong.
BEHAVIOURS = {
    "concrete_next_step_agreed": {
        "sign": 1, "stages": ALL_STAGES,
        "command": "Before you end any call, fix the next step with a day and time: "
                   "the date the student will visit, join a class or pay the token. "
                   "Do not close on \"I will think about it\".",
        "short": "fix a day and time before every call ends",
        "evidence": "{k} of {n} calls ended without a fixed day and time",
        "strength": "You fix a day and time before the call ends",
    },
    "needs_discovery_done": {
        "sign": 1, "stages": ("First_Inquiry",),
        "command": "Open every first call with questions: target exam, qualification, "
                   "attempt number and preparation so far. Start the pitch only after you "
                   "have the answers.",
        "short": "ask about the student before pitching on first calls",
        "evidence": "{k} of {n} first calls went to the pitch without asking about the student",
        "strength": "You ask about the student before pitching on first calls",
    },
    "specific_batch_or_course_chosen": {
        "sign": 1, "stages": ALL_STAGES,
        "command": "Choose one batch for the student and recommend it. Say why it fits their "
                   "exam and timing. Do not list every option.",
        "short": "recommend one batch instead of listing options",
        "evidence": "{k} of {n} calls ended without one batch agreed",
        "strength": "You narrow the student down to one batch",
    },
    "objection_left_unaddressed": {
        "sign": -1, "stages": ALL_STAGES,
        "command": "Answer every concern the student raises before you move on. If you do not "
                   "have the answer, tell the student the day you will come back with it.",
        "short": "answer every concern before moving on",
        "evidence": "{k} of {n} calls ended with a student concern still unanswered",
        "strength": "You answer the student's concerns before ending the call",
    },
    "one_way_feature_dump": {
        "sign": -1, "stages": ("First_Inquiry",),
        "command": "Stop reading out the course features. After every point, ask the student "
                   "a question and let them answer.",
        "short": "ask a question after every point instead of reading features",
        "evidence": "{k} of {n} first calls were mostly a one-way list of features",
        "strength": "You keep the student talking instead of reading out features",
    },
    "counsellor_owns_next_step": {
        "sign": 1, "stages": ALL_STAGES,
        "command": "Tell the student the exact day and time you will call back, and call at that time. "
                   "Never leave it to the student to call you.",
        "short": "own the follow-up and name the callback time",
        "evidence": "{k} of {n} calls ended without you owning the follow-up",
        "strength": "You take charge of the follow-up",
    },
    "money_step_discussed": {
        "sign": 1, "stages": ALL_STAGES,
        "command": "Make the fee concrete on the call: state the token amount, the instalment or EMI "
                   "plan and how to pay. Do not leave the fee as a number only.",
        "short": "make the payment step concrete",
        "evidence": "{k} of {n} calls ended without a concrete payment step",
        "strength": "You make the payment step concrete",
    },
    "urgency_or_offer_used": {
        "sign": 1, "stages": ALL_STAGES,
        "command": "Give the student a true reason to decide now: the batch start date, seats left or "
                   "the offer deadline. State it before the call ends.",
        "short": "give a true reason to decide now",
        "evidence": "{k} of {n} calls ended without a reason to decide now",
        "strength": "You give students a true reason to decide now",
    },
}

# Student-side reasons shown under "Why Students Did Not Join". Only what the
# student said, never a verdict on the counsellor. (An earlier column listed
# "no fixed next step was agreed" for 56 of 59 counsellors: that is how every
# lost call ends, not a reason.)
LOST_REASONS = {
    "fee_concern_raised": "Fee or budget",
    "family_approval_pending": "Waiting for family approval",
    "schedule_conflict": "Timing clash with exams, college or job",
    "distance_or_stay_issue": "Distance or accommodation",
    "competitor_comparison": "Comparing with other coaching",
}
MIN_LOST_CALLS_FOR_REASONS = 5

# Numbers are low but no single behaviour explains it: say so, and ask for a joint
# listen. Never invent a cause.
NO_GAP_BELOW_TEAM = ("No single behaviour explains the gap in our data. Listen to the two calls "
                     "listed with your team lead this week.")
MIN_REASON_SHARE = 0.25
MIN_REASON_COUNT = 3


# ==============================================================================
# STATISTICS
# ==============================================================================

def two_proportion_p(c1, n1, c2, n2):
    """Two-sided p-value for 'these two rates differ' (1.0 when too little data)."""
    if n1 < 3 or n2 < 3:
        return 1.0
    p1, p2 = c1 / n1, c2 / n2
    p = (c1 + c2) / (n1 + n2)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2))
    if se == 0:
        return 1.0
    return math.erfc(abs(p1 - p2) / se / math.sqrt(2))


# ==============================================================================
# SIGNAL FRAME
# ==============================================================================

def usable(sig):
    """A call has usable signals only when the AI read a real call summary."""
    return bool(sig) and any(v is not None for k, v in sig.items() if k in BEHAVIOUR_AND_REASON_KEYS)


BEHAVIOUR_AND_REASON_KEYS = set(BEHAVIOURS) | set(LOST_REASONS) | {"demo_or_trial_step"}


def build_frame(df, sig_by_idx):
    """One row per call that has usable signals: who, when, link, stage, intent,
    outcome (conv, NaN when still pending) and every behaviour as a True/False column."""
    rows = []
    for idx in df.index:
        s = sig_by_idx.get(idx)
        if not usable(s):
            continue
        r = df.loc[idx]
        row = {
            "idx": idx,
            "counsellor_name": r["counsellor_name"],
            "_call_dt": r["_call_dt"],
            "rec_link": r.get("recording_link", ""),
            "call_stage": s.get("call_stage", "Other"),
            "student_intent": s.get("student_intent", "Unknown"),
            "conv": (1.0 if r.get("_conv_final") else 0.0) if r.get("_decided") else math.nan,
            "src": r["src"] if "src" in df.columns else "master",
        }
        for k in BEHAVIOUR_AND_REASON_KEYS:
            row[k] = s.get(k) is True
        rows.append(row)
    cols = ["idx", "counsellor_name", "_call_dt", "rec_link", "call_stage", "student_intent",
            "conv", "src"] + sorted(BEHAVIOUR_AND_REASON_KEYS)
    return pd.DataFrame(rows, columns=cols)


def applicable(frame, key):
    """Calls where this behaviour is a fair thing to judge."""
    b = BEHAVIOURS[key]
    return frame[frame["student_intent"].isin(READY_INTENTS) & frame["call_stage"].isin(b["stages"])]


def followed(frame, key):
    """Per call: True when the counsellor did the right thing for this behaviour."""
    col = frame[key]
    return col if BEHAVIOURS[key]["sign"] > 0 else ~col


# ==============================================================================
# WHICH BEHAVIOURS REALLY MATTER (re-checked on every run)
# ==============================================================================

def validated_behaviours(labelled_frame):
    """{key: {...}} for behaviours that move conversion in the assumed direction,
    by 8+ per 100 calls, with a statistically clear difference. Computed on calls
    with a final result, ready students only, applicable stages only."""
    out = {}
    lab = labelled_frame[labelled_frame["conv"].notna()]
    for key, b in BEHAVIOURS.items():
        sub = applicable(lab, key)
        yes, no = sub[sub[key]], sub[~sub[key]]
        if len(yes) < MIN_SIDE_FOR_IMPACT or len(no) < MIN_SIDE_FOR_IMPACT:
            continue
        a, c = yes["conv"].mean(), no["conv"].mean()
        impact = 100 * (a - c)
        p = two_proportion_p(int(yes["conv"].sum()), len(yes), int(no["conv"].sum()), len(no))
        if p > IMPACT_P_MAX or abs(impact) < MIN_IMPACT or (impact > 0) != (b["sign"] > 0):
            continue
        out[key] = {"impact": round(impact, 1), "with": round(100 * a, 1),
                    "without": round(100 * c, 1), "p": round(p, 4)}
    return out


def _counts(frame, key):
    sub = applicable(frame, key)
    return int(followed(sub, key).sum()), len(sub)


def _sources(frame):
    """Where each call's summary came from. Calls still inside the 15-day buffer are
    summarised by a different (shorter) analysis than Master calls, and the same
    counsellor reads slightly worse on it. Comparing like with like removes that."""
    if "src" in frame.columns:
        return frame["src"]
    return pd.Series("master", index=frame.index)


def _against_team(my_sub, rest_sub, key):
    """(my follow rate, rate expected from the team on the SAME mix of sources, p-value).

    Each of the counsellor's calls is compared with how the rest of the team does on
    calls of the same source, so a counsellor whose calls are mostly 'buffer' calls is
    not marked down for how those summaries read."""
    mine, rest = followed(my_sub, key), followed(rest_sub, key)
    rest_rate = float(rest.mean())
    by_src = rest.groupby(_sources(rest_sub)).mean()
    p_i = _sources(my_sub).map(by_src).fillna(rest_rate).astype(float)
    k = int(mine.sum())
    var = float((p_i * (1 - p_i)).sum())
    if var <= 0:
        return k / len(mine), float(p_i.mean()), 1.0
    z = (k - float(p_i.sum())) / math.sqrt(var)
    return k / len(mine), float(p_i.mean()), math.erfc(abs(z) / math.sqrt(2))


def _impact_line(v, sign):
    """The numbers behind a command, in the direction a counsellor can check."""
    hi, lo = (v["with"], v["without"]) if sign > 0 else (v["without"], v["with"])
    return (f"In our calls with students who sounded ready, about {hi:.0f} in 100 joined when this "
            f"was done right, against about {lo:.0f} in 100 when it was not.")


# ==============================================================================
# COMMANDS AND STRENGTHS FOR ONE COUNSELLOR
# ==============================================================================

def assess(my_frame, team_frame, valid):
    """Compare one counsellor's recent calls with the rest of the team.

    my_frame: the counsellor's calls in the insight window.
    team_frame: ALL counsellors' calls in the same window (self is removed here).
    valid: output of validated_behaviours().

    Returns (commands, strengths, info). commands/strengths are sorted most
    important first; info carries how many calls each judgement rests on."""
    commands, strengths = [], []
    rest = team_frame[team_frame["counsellor_name"] != (my_frame["counsellor_name"].iloc[0]
                                                        if len(my_frame) else None)]
    enough = False
    for key, v in valid.items():
        k_me, n_me = _counts(my_frame, key)
        if n_me < MIN_APPLICABLE_CALLS:
            continue
        enough = True
        _, n_rest = _counts(rest, key)
        if n_rest < MIN_APPLICABLE_CALLS:
            continue
        my_rate, rest_rate, p = _against_team(applicable(my_frame, key), applicable(rest, key), key)
        gap = rest_rate - my_rate          # >0: counsellor follows it LESS than the team
        if p >= GAP_P_MAX or abs(gap) < MIN_GAP_VS_TEAM:
            continue
        b = BEHAVIOURS[key]
        item = {"key": key, "score": abs(gap) * abs(v["impact"]), "n": n_me,
                "my_rate": my_rate, "team_rate": rest_rate}
        if gap > 0:
            if n_me - k_me < MIN_MISSED_CALLS:
                continue
            item.update({
                "text": b["command"],
                "short": b["short"],
                "evidence": b["evidence"].format(k=n_me - k_me, n=n_me)
                            + f" (rest of the team: {round(100 * (1 - rest_rate))} in every 100).",
                "why": _impact_line(v, b["sign"]),
            })
            commands.append(item)
        else:
            item.update({"text": f"{b['strength']} in {k_me} of {n_me} calls "
                                 f"(rest of the team: {round(100 * rest_rate)} in every 100). Keep doing it."})
            strengths.append(item)
    commands.sort(key=lambda x: -x["score"])
    strengths.sort(key=lambda x: -x["score"])
    return commands[:MAX_COMMANDS], strengths[:1], {"enough_calls": enough}


def _newest_ready_first(rows, exclude, limit):
    if rows.empty:
        return []
    rows = rows.copy()
    rows["_rank"] = rows["student_intent"].map({"High": 0, "Medium": 1}).fillna(2)
    rows = rows.sort_values(["_rank", "_call_dt"], ascending=[True, False])
    out = []
    for link in rows["rec_link"]:
        link = str(link)
        if link.startswith("http") and link not in exclude and link not in out:
            out.append(link)
        if len(out) == limit:
            break
    return out


def review_links(my_frame, key, exclude=(), limit=MAX_REVIEW_LINKS):
    """Recordings where the counsellor missed this behaviour, students who sounded
    ready first, newest first. Lets a manager verify the command by listening.
    `exclude` keeps one recording from being listed under two commands."""
    sub = applicable(my_frame, key)
    return _newest_ready_first(sub[~followed(sub, key)], set(exclude), limit)


def lost_ready_links(my_frame, exclude=(), limit=MAX_REVIEW_LINKS):
    """Lost calls with students who sounded ready: the calls most worth a joint listen
    when the numbers are low but no single behaviour explains it."""
    lost = my_frame[(my_frame["conv"] == 0) & my_frame["student_intent"].isin(READY_INTENTS)]
    return _newest_ready_first(lost, set(exclude), limit)


def lost_reason_text(lost_frame):
    """Student-side reasons among a counsellor's lost calls, with counts."""
    n = len(lost_frame)
    if n < MIN_LOST_CALLS_FOR_REASONS:
        return "Not enough lost calls to tell"
    found = []
    for key, label in LOST_REASONS.items():
        k = int(lost_frame[key].sum())
        if k >= MIN_REASON_COUNT and k / n >= MIN_REASON_SHARE:
            found.append((k, label))
    found.sort(reverse=True)
    if not found:
        return "No single reason stands out"
    return "; ".join(f"{label} ({k} of {n})" for k, label in found[:2])


# ==============================================================================
# SUMMARY (written from the facts above, so it can never add anything new)
# ==============================================================================

def summary_text(n_results, standing, trend, commands, strengths, lead_note, enough_calls):
    parts = []
    if n_results == 0:
        parts.append("No calls with a final result in this period yet.")
    elif standing == "Too few calls to compare":
        parts.append(f"Only {n_results} call{'s' if n_results != 1 else ''} with a final result, "
                     f"so this is an early read.")
    else:
        parts.append({"Above team": "Your admissions are above the team average.",
                      "Below team": "Your admissions are below the team average.",
                      "In line with team": "Your admissions are in line with the team average."}[standing])
    if trend in ("Improving", "Dropping"):
        parts.append(f"The trend is {trend.lower()}.")
    if lead_note:
        parts.append(lead_note)
    if commands:
        parts.append(f"First priority: {commands[0]['short']}.")
        if len(commands) > 1:
            parts.append(f"Second: {commands[1]['short']}.")
    elif standing == "Below team" and enough_calls:
        parts.append(NO_GAP_BELOW_TEAM)
    elif strengths:
        parts.append("No gap against the team this month. Keep your routine.")
    elif enough_calls:
        parts.append("No clear gap against the team this month. Keep your routine.")
    else:
        parts.append("Too few recent calls to name a fix. Keep sending recordings.")
    return " ".join(parts)


# ==============================================================================
# PROGRESS: did the counsellor change the behaviour we told them about?
# ==============================================================================

def progress_for(frame, name, key, prev_start, prev_end, now_start, now_end):
    """Follow-rate of one behaviour in two periods. Returns a dict for the Progress tab.

    Only calls with a final result are used (Master summaries in both periods), so
    the two periods are written the same way and the comparison is like for like."""
    mine = frame[(frame["counsellor_name"] == name) & frame["conv"].notna()]
    prev = mine[(mine["_call_dt"] >= prev_start) & (mine["_call_dt"] < prev_end)]
    now = mine[(mine["_call_dt"] >= now_start) & (mine["_call_dt"] < now_end)]
    k0, n0 = _counts(prev, key)
    k1, n1 = _counts(now, key)
    out = {"n_prev": n0, "k_prev": k0, "n_now": n1, "k_now": k1,
           "rate_prev": (round(100 * k0 / n0) if n0 else ""),
           "rate_now": (round(100 * k1 / n1) if n1 else "")}
    if n0 < MIN_CALLS_FOR_PROGRESS or n1 < MIN_CALLS_FOR_PROGRESS:
        out.update(change="", status="Too few calls to tell")
        return out
    change = k1 / n1 - k0 / n0
    p = two_proportion_p(k1, n1, k0, n0)
    out["change"] = round(100 * change)
    if p < PROGRESS_P_MAX and change >= PROGRESS_MIN_CHANGE:
        out["status"] = "Improved"
    elif p < PROGRESS_P_MAX and change <= -PROGRESS_MIN_CHANGE:
        out["status"] = "Slipped"
    else:
        out["status"] = "No clear change"
    return out
