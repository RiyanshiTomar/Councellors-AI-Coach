"""
================================================================================
 COUNSELLOR OVERVIEW + DASHBOARD + PROGRESS
================================================================================
Builds these tabs in Sheet 1 from Master_Call_Intelligence (read only):

  Counsellor_Overview   one row per counsellor: results, standing, trend, what is
                        working and up to three COMMANDS ("Do this next"), each
                        with its evidence and recordings to listen to.
  Counsellor_Dashboard  one row per counsellor, all-time.
  Counsellor_Trends     admissions per 100 calls, month by month (last 6 periods).
  Counsellor_Progress   did the counsellor change the behaviour we told them to
                        change? Latest 30 days against the 30 days before.
  Action_Log            append-only record of which command was given when.
  Counsellor_Overview_History  daily snapshot of the Overview (never cleared).

TWO WINDOWS, ON PURPOSE
  * RESULTS (admissions per 100 calls) use calls from 45 to 15 days ago. A lost
    call is only known to be lost 15 days after the call, so newer calls would
    make everyone look better than they are.
  * BEHAVIOUR INSIGHTS (the commands) use the LATEST 30 DAYS of calls, including
    calls still inside the 15-day buffer. What a counsellor said on a call does
    not depend on the outcome, so there is no reason to wait.

WHAT IS NEVER GUESSED (see insight_engine.py for the rules)
  A command is issued only if the behaviour really moves conversion in our data,
  the comparison is fair, and the counsellor is clearly behind the team on enough
  calls. The summary is written from those facts by code, not by AI, so it cannot
  add a claim that is not in the data.

USAGE:
    python counsellor_overview.py             # build and write the tabs
    python counsellor_overview.py --preview   # read only: print and save the
                                              # insights, write nothing, no AI cost
================================================================================
"""

import os
import re
import sys
import json
import math
import sqlite3
import logging
from datetime import datetime, timedelta
from collections import Counter

import pandas as pd
import gspread
from google.oauth2 import service_account
from google import genai

import call_signals as cs
import usage_log
import insight_engine as ie
from counsellor_names import canonical_name
from project_config import (
    CREDENTIALS_JSON_PATH, SOURCE_SPREADSHEET_ID, GEMINI_LOCATION,
    MATURITY_DAYS, OVERVIEW_WINDOW_DAYS,
)
from sheet_safety import append_rows_safe

# ==============================================================================
# CONFIG
# ==============================================================================

MASTER_TAB = "Master_Call_Intelligence"
PREDICTIONS_TAB = "Conversion_Predictions"
OVERVIEW_TAB = "Counsellor_Overview"
DASHBOARD_TAB = "Counsellor_Dashboard"
TRENDS_TAB = "Counsellor_Trends"
PROGRESS_TAB = "Counsellor_Progress"
ACTION_LOG_TAB = "Action_Log"
HISTORY_TAB = "Counsellor_Overview_History"
REMARKS_HISTORY_TAB = "Counsellor_Overview_Remarks_History"
REMARKS_HISTORY_HEADERS = ["date", "counsellor_name", "remarks"]

WINDOW_DAYS = OVERVIEW_WINDOW_DAYS      # results window
INSIGHT_WINDOW_DAYS = 30                # behaviour window: the latest 30 days of calls
PROGRESS_TRACK_DAYS = 120               # a command stays on the Progress tab this long
PRE_ENROLLED_TOLERANCE = 2              # joined more than 2 days BEFORE the call = service call

MIN_CALLS_FOR_CONFIDENCE = 8            # fewer calls -> no rate, no standing
STANDING_MARGIN = 5.0                   # +-5 admissions per 100 calls = "in line with team"
LEAD_MIX_GAP = 0.15                     # 15+ points more not-ready students than the team
MIN_CALLS_FOR_LEAD_NOTE = 10

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE_PATH = os.path.join(SCRIPT_DIR, "counsellor_overview.log")
STATE_DB_PATH = os.path.join(SCRIPT_DIR, "pipeline_state.db")
PENDING_CACHE_PATH = os.path.join(SCRIPT_DIR, "pending_analysis_cache.json")
PREVIEW_PATH = os.path.join(SCRIPT_DIR, "insights_preview.txt")

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/cloud-platform",
]
SCOPES_READONLY = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

CONVERTED_TAG = "Converted (Yes)"
NOT_CONVERTED_TAG = "Not Converted"

OVERVIEW_HEADERS = [
    "Counsellor", "Period", "Calls", "Admissions", "Admissions per 100 Calls",
    "Team Average per 100 Calls", "Standing", "Trend", "What's Working",
    "Do This Next (most important first)", "Calls To Review",
    "Why Students Did Not Join", "Hot Leads To Call Now", "Summary", "Remarks",
]

DASHBOARD_HEADERS = [
    "Counsellor", "Calls Analysed (all time)", "Admissions (all time)",
    "Admissions per 100 Calls (all time)", "Calls In Last 30 Days", "Latest Call",
    "Trend", "Top Thing To Fix",
]

PROGRESS_HEADERS = [
    "Counsellor", "Command Given", "First Given On", "Still Flagged",
    "Calls (Earlier Period)", "Followed In Earlier Period (per 100 calls)",
    "Calls (Latest Period)", "Followed In Latest Period (per 100 calls)",
    "Change (per 100 calls)", "Progress",
    "Admissions per 100 (Earlier Period)", "Admissions per 100 (Latest Period)",
    "Periods Compared",
]

ACTION_LOG_HEADERS = ["Date Given", "Counsellor", "Command Key", "Command"]

HISTORY_HEADERS = [
    "Run Date", "Period Start", "Period End", "Counsellor", "Calls", "Admissions",
    "Admissions per 100 Calls", "Previous Period per 100 Calls", "Trend",
    "Standing vs Team", "What's Working", "Action 1", "Action 2", "Action 3",
    "Summary",
]


# ==============================================================================
# LOGGING
# ==============================================================================

def setup_logging():
    logger = logging.getLogger("counsellor_overview")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(LOG_FILE_PATH, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    logger.addHandler(ch)
    logging.getLogger("call_signals").handlers = logger.handlers
    logging.getLogger("call_signals").setLevel(logging.INFO)
    return logger


log = setup_logging()


# ==============================================================================
# SHEET HELPERS
# ==============================================================================

def get_records_safe(ss, tab_name):
    try:
        return ss.worksheet(tab_name).get_all_records()
    except gspread.exceptions.WorksheetNotFound:
        log.warning(f"Tab '{tab_name}' not found -- skipped.")
        return []


def ensure_tab(ss, tab_name, headers, rows=2000, cols=None):
    cols = cols or max(20, len(headers) + 2)
    try:
        ws = ss.worksheet(tab_name)
    except gspread.exceptions.WorksheetNotFound:
        ws = ss.add_worksheet(title=tab_name, rows=rows, cols=cols)
        ws.append_row(headers)
        return ws
    if ws.col_count < len(headers):
        ws.add_cols(len(headers) - ws.col_count)
    return ws


def _cell(v):
    """Only plain scalars go to the sheet (Excel-safe)."""
    if isinstance(v, (list, tuple)):
        return " | ".join(str(x) for x in v)
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    if v is None:
        return ""
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return ""
    if hasattr(v, "item"):            # numpy scalar -> plain Python
        return v.item()
    return v


def rewrite_tab(ss, tab_name, headers, rows):
    """Clear a derived tab and write header + rows in one go."""
    ws = ensure_tab(ss, tab_name, headers)
    values = [headers] + [[_cell(v) for v in r] for r in rows]
    ws.clear()
    # size the grid to exactly fit the data (no leftover rows from older runs)
    ws.resize(rows=max(len(values), 2), cols=len(headers))
    ws.update(range_name="A1", values=values)
    lock_rows_together(ws)
    return ws


def lock_rows_together(ws):
    """Freeze the header and put a filter on the WHOLE table.

    On 6 Oct the Overview showed Rizu's insight on Amita's row: someone had
    sorted only columns A:T (by Lifetime Calls), so the left half of every
    row moved and the right half did not. With a filter on the full width,
    sorting from the header's filter button always moves whole rows."""
    try:
        ws.freeze(rows=1)
        ws.set_basic_filter()
    except Exception as e:  # cosmetic; never fail the run for this
        log.warning(f"Could not add the filter on '{ws.title}': {e}")


def archive_remarks_before_overwrite(ss, ws, id_cols, remarks_col, history_tab, history_headers):
    """Save any manually typed remarks before the tab is rebuilt."""
    try:
        existing_rows = ws.get_all_records()
    except Exception as e:
        log.warning(f"Could not read old rows of {ws.title}: {e} -- remarks not archived.")
        return
    today = datetime.now().strftime("%Y-%m-%d")
    to_archive = []
    for row in existing_rows:
        remark = str(row.get(remarks_col, "")).strip()
        if remark:
            ids = [str(row.get(c) or row.get(f"{c} Name", "")).strip() for c in id_cols]
            to_archive.append([today] + ids + [remark])
    if to_archive:
        hist_ws = ensure_tab(ss, history_tab, history_headers)
        append_rows_safe(hist_ws, to_archive)
        log.info(f"{len(to_archive)} remark(s) saved to '{history_tab}'.")


def fmt_date(ts):
    return pd.Timestamp(ts).strftime("%d %b %Y")


# ==============================================================================
# STATS (fair comparisons on small samples)
# ==============================================================================

two_proportion_p = ie.two_proportion_p


def classify_trend(c_now, n_now, c_prev, n_prev, had_earlier=False):
    """'Improving' / 'Dropping' only when the change is real, else 'Steady'."""
    if n_now == 0:
        return "No calls this period"
    if n_prev == 0:
        return "No calls in the previous period" if had_earlier else "New (no earlier calls)"
    if n_now < 5 or n_prev < 5:
        return "Too few calls to tell"
    p = two_proportion_p(c_now, n_now, c_prev, n_prev)
    delta = (c_now / n_now) - (c_prev / n_prev)
    if p >= 0.20 or abs(delta) < 0.05:
        return "Steady"
    return "Improving" if delta > 0 else "Dropping"


# ==============================================================================
# WINDOWS AND LABELS
# ==============================================================================

def prepare_master(mdf):
    """Clean Master rows and add helper columns:
      _call_dt, _join_dt, _lag, _pre_enrolled (service call), _conv_final, _decided."""
    df = mdf.copy()
    df["counsellor_name"] = df["counsellor_name"].map(canonical_name)
    df["conversion_tag"] = df["conversion_tag"].astype(str).str.strip()
    df["_call_dt"] = pd.to_datetime(df["call_date"].astype(str), errors="coerce")
    jd = df.get("joining_date")
    if jd is None:
        df["_join_dt"] = pd.NaT
    else:
        s = jd.astype(str).str.strip()
        parsed = pd.to_datetime(s, errors="coerce", format="%d %b %Y")
        df["_join_dt"] = parsed.fillna(pd.to_datetime(s, errors="coerce"))
    df["_lag"] = (df["_join_dt"] - df["_call_dt"]).dt.days
    is_conv = df["conversion_tag"] == CONVERTED_TAG
    df["_pre_enrolled"] = is_conv & (df["_lag"] < -PRE_ENROLLED_TOLERANCE)
    df["_conv_final"] = is_conv
    df["_decided"] = df["conversion_tag"].isin([CONVERTED_TAG, NOT_CONVERTED_TAG])
    return df


def compute_windows(today=None):
    """(cur_start, cur_end, prev_start, prev_end): 30-day windows that end
    MATURITY_DAYS ago, so every call in them has a final result."""
    today = pd.Timestamp(today or datetime.now().date())
    cur_end = today - timedelta(days=MATURITY_DAYS)
    cur_start = cur_end - timedelta(days=WINDOW_DAYS)
    prev_end = cur_start
    prev_start = prev_end - timedelta(days=WINDOW_DAYS)
    return cur_start, cur_end, prev_start, prev_end


def window_slice(df, start, end):
    m = (df["_call_dt"] >= start) & (df["_call_dt"] < end) & df["_decided"] & (~df["_pre_enrolled"])
    return df[m]


def rate_of(grp):
    n = len(grp)
    c = int(grp["_conv_final"].sum())
    return c, n, (round(100 * c / n, 1) if n else 0.0)


def rate_of_actual(grp):
    n = len(grp)
    c = int((grp["conversion_tag"] == CONVERTED_TAG).sum())
    return c, n, (round(100 * c / n, 1) if n else 0.0)


# ==============================================================================
# CALLS STILL INSIDE THE 15-DAY BUFFER
# ==============================================================================

def _file_id(link):
    m = re.search(r"/d/([A-Za-z0-9_-]+)", str(link or ""))
    return m.group(1) if m else str(link or "").strip()


def load_recent_pending(known_links, since):
    """Analysed calls that are still inside the 15-day buffer (so not in Master yet).

    They carry no result, but what the counsellor said on them is already known,
    which is what lets the insights cover the LATEST 30 days. Read from the state
    DB and the predictor's analysis cache. Returns the same columns the Master
    frame uses."""
    cols = ["counsellor_name", "recording_link", "_call_dt", "call_description",
            "_decided", "_conv_final", "_pre_enrolled", "conversion_tag"]
    empty = pd.DataFrame(columns=cols)
    if not (os.path.exists(STATE_DB_PATH) and os.path.exists(PENDING_CACHE_PATH)):
        return empty
    try:
        with open(PENDING_CACHE_PATH, "r", encoding="utf-8") as f:
            cache = json.load(f)
        conn = sqlite3.connect(f"file:{STATE_DB_PATH}?mode=ro", uri=True)
        rows = conn.execute("""SELECT file_id, counsellor_name, rec_link, created_time
                               FROM file_status WHERE status = 'SKIPPED_RECENT'""").fetchall()
        conn.close()
    except Exception as e:
        log.warning(f"Could not read pending calls ({e}); insights use Master calls only.")
        return empty
    known = {_file_id(x) for x in known_links}
    out = []
    for file_id, name, link, created in rows:
        entry = cache.get(str(file_id))
        desc = entry.get("call_description") if isinstance(entry, dict) else None
        if not desc or _file_id(link) in known:
            continue
        dt = pd.to_datetime(created, errors="coerce", utc=True)
        if pd.isna(dt):
            continue
        dt = dt.tz_convert("Asia/Kolkata").tz_localize(None).normalize()
        if dt < since:
            continue
        out.append({"counsellor_name": canonical_name(name), "recording_link": link,
                    "_call_dt": dt, "call_description": desc, "_decided": False,
                    "_conv_final": False, "_pre_enrolled": False, "conversion_tag": "Pending"})
    return pd.DataFrame(out, columns=cols) if out else empty


def cached_signals(texts):
    """Signals from the cache only (preview mode: no AI call, no cost)."""
    cache = cs.load_cache()
    out = {}
    for rid, txt in texts.items():
        s = str(txt or "").strip()
        if len(s) < 40:
            continue
        hit = cache.get(cs.text_key(s)[0])
        if isinstance(hit, dict):
            out[rid] = hit
    return out


# ==============================================================================
# TRENDS TAB  (one row per counsellor, one column per 30-day period)
# ==============================================================================

TREND_PERIODS = 6          # how many 30-day periods to show
TREND_MIN_CALLS = 5        # fewer calls than this -> cell left blank


def build_trend_table(df, today=None, periods=TREND_PERIODS):
    """Admissions per 100 calls for each counsellor in each 30-day period.

    Periods line up with the Overview window (each ends MATURITY_DAYS ago or
    earlier), so every number is final. Oldest period on the left, newest on
    the right. Returns (headers, rows); the first row is the whole team."""
    cur_start, cur_end, _, _ = compute_windows(today)
    bounds = []
    for k in range(periods - 1, -1, -1):
        end = cur_end - timedelta(days=WINDOW_DAYS * k)
        bounds.append((end - timedelta(days=WINDOW_DAYS), end))
    labels = [f"{pd.Timestamp(a).strftime('%d %b')} to "
              f"{pd.Timestamp(b - timedelta(days=1)).strftime('%d %b')}" for a, b in bounds]
    headers = (["Counsellor", "Trend (latest vs previous period)"]
               + [f"Per 100 Calls: {lab}" for lab in labels]
               + ["Calls In Latest Period"])

    def row_for(name, grp):
        cells, counts = [], []
        for a, b in bounds:
            c, n, r = rate_of(window_slice(grp, a, b))
            counts.append((c, n))
            cells.append(r if n >= TREND_MIN_CALLS else "")
        (c_prev, n_prev), (c_now, n_now) = counts[-2], counts[-1]
        earlier = bool((grp["_decided"] & (grp["_call_dt"] < bounds[-2][0])).any())
        return [name, classify_trend(c_now, n_now, c_prev, n_prev, earlier)] + cells + [n_now]

    oldest = bounds[0][0]
    recent = window_slice(df, oldest, cur_end)
    rows = [row_for("TEAM (all counsellors)", df)]
    for name in sorted(set(recent["counsellor_name"]), key=str.lower):
        rows.append(row_for(name, df[df["counsellor_name"] == name]))
    return headers, rows


# ==============================================================================
# STATE DB COUNTS (recordings received per counsellor)
# ==============================================================================

def history_tab_name(ss):
    """The old history tab (Hinglish, different columns) is kept untouched;
    the new format goes to a "_v2" tab in that case."""
    try:
        first = ss.worksheet(HISTORY_TAB).row_values(1)
    except gspread.exceptions.WorksheetNotFound:
        return HISTORY_TAB
    return HISTORY_TAB if (not first or first == HISTORY_HEADERS) else HISTORY_TAB + "_v2"


# ==============================================================================
# BUILD EVERY TABLE (pure: no sheet access, so it can be tested and previewed)
# ==============================================================================

def format_commands(commands):
    lines = []
    for i, c in enumerate(commands, start=1):
        lines.append(f"{i}. {c['text']}\n   Why: {c['evidence']} {c['why']}")
    return "\n".join(lines)


def build_tables(mdf, pending_df, extract, hot_by_name, given_on, today=None):
    """Everything the tabs need. `extract` maps {row_id: call_description} to
    signals; `given_on` is {(counsellor, command_key): 'YYYY-MM-DD'} from Action_Log.

    Returns a dict with overview_rows, history_rows, dashboard_rows, progress_rows,
    new_log_rows, summary (for logging) and the period labels."""
    today = pd.Timestamp(today or datetime.now().date())
    today_str = today.strftime("%Y-%m-%d")
    cur_start, cur_end, prev_start, prev_end = compute_windows(today)
    ins_end = today + timedelta(days=1)
    ins_start = ins_end - timedelta(days=INSIGHT_WINDOW_DAYS)
    pprev_start = ins_start - timedelta(days=INSIGHT_WINDOW_DAYS)

    cur_df = window_slice(mdf, cur_start, cur_end)
    prev_df = window_slice(mdf, prev_start, prev_end)
    all_decided = mdf[mdf["_decided"] & (~mdf["_pre_enrolled"])]

    # --- every call we can read behaviour from: Master + calls in the 15-day buffer ---
    cols = ["counsellor_name", "recording_link", "_call_dt", "call_description",
            "_decided", "_conv_final"]
    parts = [all_decided[cols].assign(src="master")]
    if pending_df is not None and not pending_df.empty:
        parts.append(pending_df[cols].assign(src="pending"))
    pool = pd.concat(parts, ignore_index=True)
    sig = extract(dict(zip(pool.index, pool["call_description"]))) if len(pool) else {}
    frame = ie.build_frame(pool, sig)
    valid = ie.validated_behaviours(frame)
    for k, v in sorted(valid.items(), key=lambda kv: -abs(kv[1]["impact"])):
        log.info(f"  Rule on: {k} (impact {v['impact']:+.1f} per 100 calls)")
    off = [k for k in ie.BEHAVIOURS if k not in valid]
    if off:
        log.info(f"  Rule off (not proven in our data): {', '.join(off)}")

    recent = frame[(frame["_call_dt"] >= ins_start) & (frame["_call_dt"] < ins_end)]
    result_frame = frame[(frame["_call_dt"] >= cur_start) & (frame["_call_dt"] < cur_end)
                         & frame["conv"].notna()]
    team_low = float((result_frame["student_intent"] == "Low").mean()) if len(result_frame) else 0.0

    # --- team average (median of counsellors with enough calls) ---
    per_now = {name: rate_of(grp) for name, grp in cur_df.groupby("counsellor_name")}
    eligible = [r for (c, n, r) in per_now.values() if n >= MIN_CALLS_FOR_CONFIDENCE]
    team_avg = round(float(pd.Series(eligible).median()), 1) if eligible else (
        round(100 * cur_df["_conv_final"].mean(), 1) if len(cur_df) else 0.0)

    period = (f"Results: {fmt_date(cur_start)} to {fmt_date(cur_end - timedelta(days=1))}\n"
              f"Insights: {fmt_date(ins_start)} to {fmt_date(today)}")
    names = sorted(set(per_now) | set(recent["counsellor_name"]), key=str.lower)
    prev_by_name = {k: v for k, v in prev_df.groupby("counsellor_name")}

    overview_rows, history_rows, status_by_name, cmds_by_name = [], [], {}, {}
    for name in names:
        grp = cur_df[cur_df["counsellor_name"] == name]
        conv, n, rate = per_now.get(name, (0, 0, 0.0))
        pgrp = prev_by_name.get(name)
        p_conv, p_n, p_rate = rate_of(pgrp) if pgrp is not None else (0, 0, 0.0)
        earlier = bool(((all_decided["counsellor_name"] == name)
                        & (all_decided["_call_dt"] < prev_start)).any())
        trend = classify_trend(conv, n, p_conv, p_n, earlier)
        if n >= MIN_CALLS_FOR_CONFIDENCE:
            standing = ("Above team" if rate > team_avg + STANDING_MARGIN else
                        "Below team" if rate < team_avg - STANDING_MARGIN else "In line with team")
        else:
            standing = "Too few calls to compare"

        my_recent = recent[recent["counsellor_name"] == name]
        commands, strengths, info = ie.assess(my_recent, recent, valid)
        cmds_by_name[name] = commands

        # lead quality: say so when a counsellor got clearly more not-ready students
        lead_note = ""
        mine_res = result_frame[result_frame["counsellor_name"] == name]
        if len(mine_res) >= MIN_CALLS_FOR_LEAD_NOTE:
            my_low = float((mine_res["student_intent"] == "Low").mean())
            if my_low - team_low >= LEAD_MIX_GAP:
                lead_note = (f"{round(100 * my_low)} in 100 of your calls were with students not ready "
                             f"to decide (team: {round(100 * team_low)} in 100), which lowers admissions.")
        reasons = ie.lost_reason_text(mine_res[mine_res["conv"] == 0])

        if commands:
            do_next = format_commands(commands)
            links, used = [], set()
            for i, c in enumerate(commands, start=1):
                ls = ie.review_links(my_recent, c["key"], exclude=used)
                used.update(ls)
                if ls:
                    links.append(f"{i}. " + "  ".join(ls))
            review = "\n".join(links)
        elif info["enough_calls"] and standing == "Below team":
            do_next = ie.NO_GAP_BELOW_TEAM
            mine_lost = frame[(frame["counsellor_name"] == name) & (frame["_call_dt"] >= pprev_start)]
            review = "  ".join(ie.lost_ready_links(mine_lost))
        elif info["enough_calls"]:
            do_next, review = "No clear gap against the team this month. Keep your routine.", ""
        else:
            do_next = (f"Not enough recent calls to name a fix (needs {ie.MIN_APPLICABLE_CALLS}+ calls "
                       f"with students who sounded ready in the last {INSIGHT_WINDOW_DAYS} days).")
            review = ""
        working = strengths[0]["text"] if strengths else ""
        summary = ie.summary_text(n, standing, trend, commands, strengths, lead_note,
                                  info["enough_calls"])
        shown_rate = rate if n >= MIN_CALLS_FOR_CONFIDENCE else "Too few calls"
        overview_rows.append([
            name, period, n, conv, shown_rate, team_avg, standing, trend, working,
            do_next, review, reasons, hot_by_name.get(name, 0), summary, "",
        ])
        acts = ([c["text"] for c in commands] + ["", "", ""])[:3]
        history_rows.append([
            today_str, cur_start.strftime("%Y-%m-%d"), (cur_end - timedelta(days=1)).strftime("%Y-%m-%d"),
            name, n, conv, rate, (p_rate if p_n else ""), trend, standing,
            working, acts[0], acts[1], acts[2], summary,
        ])
        top = commands[0]["short"] if commands else ""
        status_by_name[name] = (standing, trend, top[:1].upper() + top[1:])

    # --- Counsellor_Dashboard (all-time) ---
    last30_start = today - timedelta(days=30)
    dash_rows = []
    all_names = sorted(set(mdf["counsellor_name"]) | set(names), key=str.lower)
    for name in all_names:
        g = all_decided[all_decided["counsellor_name"] == name]
        g_all = mdf[mdf["counsellor_name"] == name]
        conv, n, rate = rate_of_actual(g)
        standing, trend, top_action = status_by_name.get(name, ("No calls this period", "", ""))
        dates = g_all["_call_dt"].dropna()
        dash_rows.append([
            name, len(g_all), conv, (rate if n else ""),
            int((g_all["_call_dt"] >= last30_start).sum()),
            dates.max().strftime("%Y-%m-%d") if len(dates) else "",
            trend or "No calls this period", top_action,
        ])

    # --- Counsellor_Progress: did they act on the commands? ---
    # Compared on calls with a final result in both periods (written by the same
    # analysis), so a change in the numbers is a change in the counsellor.
    periods_compared = (f"{fmt_date(cur_start)} to {fmt_date(cur_end - timedelta(days=1))} "
                        f"vs {fmt_date(prev_start)} to {fmt_date(prev_end - timedelta(days=1))}")
    progress_rows, new_log_rows, tally = [], [], Counter()
    for name in names:
        keys = [c["key"] for c in cmds_by_name.get(name, [])]
        for (nm, key), given in given_on.items():
            if nm != name or key in keys or key not in ie.BEHAVIOURS:
                continue
            age = (today - pd.Timestamp(given)).days if given else 0
            if age <= PROGRESS_TRACK_DAYS:
                keys.append(key)
        for key in keys:
            first = given_on.get((name, key))
            if not first:
                first = today_str
                new_log_rows.append([today_str, name, key, ie.BEHAVIOURS[key]["command"]])
            p = ie.progress_for(frame, name, key, prev_start, prev_end, cur_start, cur_end)
            still = any(c["key"] == key for c in cmds_by_name.get(name, []))
            pc = rate_of(prev_by_name[name]) if name in prev_by_name else (0, 0, 0.0)
            nc = per_now.get(name, (0, 0, 0.0))
            short = ie.BEHAVIOURS[key]["short"]
            progress_rows.append([
                name, short[:1].upper() + short[1:], first, "Yes" if still else "No",
                p["n_prev"], p["rate_prev"], p["n_now"], p["rate_now"], p["change"], p["status"],
                pc[2] if pc[1] >= MIN_CALLS_FOR_CONFIDENCE else "",
                nc[2] if nc[1] >= MIN_CALLS_FOR_CONFIDENCE else "", periods_compared,
            ])
            tally[p["status"]] += 1
    progress_rows.sort(key=lambda r: (str(r[0]).lower(), r[1]))
    team_prev = rate_of(prev_df)[2] if len(prev_df) else ""
    team_now = rate_of(cur_df)[2] if len(cur_df) else ""
    team_row = ["TEAM (all counsellors)",
                f"{tally['Improved']} improved, {tally['No clear change']} no clear change, "
                f"{tally['Slipped']} slipped, {tally['Too few calls to tell']} too few calls",
                "", "", "", "", "", "", "", f"{sum(tally.values())} commands tracked", team_prev, team_now,
                periods_compared]
    progress_rows.insert(0, team_row)

    return {
        "overview_rows": overview_rows, "history_rows": history_rows,
        "dashboard_rows": dash_rows, "progress_rows": progress_rows,
        "new_log_rows": new_log_rows, "valid": valid, "team_avg": team_avg,
        "period": period, "cur_start": cur_start, "cur_end": cur_end,
        "tally": dict(tally),
    }


# ==============================================================================
# MAIN
# ==============================================================================

def read_hot_leads(ss):
    pred_records = get_records_safe(ss, PREDICTIONS_TAB)
    pdf = pd.DataFrame(pred_records) if pred_records else pd.DataFrame()
    hot = Counter()
    if not pdf.empty and "Counsellor Name" in pdf.columns and "Follow-Up Priority" in pdf.columns:
        pdf["Counsellor Name"] = pdf["Counsellor Name"].map(canonical_name)
        sel = pdf[pdf["Follow-Up Priority"].astype(str).str.strip().str.lower() == "high"]
        hot.update(sel["Counsellor Name"])
    return hot


def read_action_log(ss):
    given = {}
    for r in get_records_safe(ss, ACTION_LOG_TAB):
        name, key = canonical_name(r.get("Counsellor", "")), str(r.get("Command Key", "")).strip()
        date = str(r.get("Date Given", "")).strip()
        if name and key and date and ((name, key) not in given or date < given[(name, key)]):
            given[(name, key)] = date
    return given


def load_master(ss):
    master_records = get_records_safe(ss, MASTER_TAB)
    if not master_records:
        return None
    mdf = pd.DataFrame(master_records)
    mdf = mdf[mdf["ai_status"].astype(str).str.upper() == "COMPLETED"].copy()
    mdf = prepare_master(mdf)
    return mdf[mdf["counsellor_name"] != ""]


def write_preview(out):
    lines = [f"Insights preview (nothing was written to the sheet). Team average: {out['team_avg']} per 100.",
             "Rules that are ON: " + (", ".join(out["valid"]) or "none"), ""]
    for r in out["overview_rows"]:
        lines += [f"=== {r[0]}  |  calls {r[2]}, admissions {r[3]}, per 100: {r[4]}  |  {r[6]}  |  trend: {r[7]}",
                  f"Working: {r[8] or '-'}", f"Do this next:\n{r[9]}", f"Calls to review:\n{r[10] or '-'}",
                  f"Why students did not join: {r[11]}", f"Summary: {r[13]}", ""]
    lines += ["", "COUNSELLOR_PROGRESS (latest results period vs the period before)", " | ".join(PROGRESS_HEADERS)]
    lines += [" | ".join(str(x) for x in r) for r in out["progress_rows"]]
    text = "\n".join(lines)
    with open(PREVIEW_PATH, "w", encoding="utf-8") as f:
        f.write(text)
    log.info(f"Preview saved to {PREVIEW_PATH}")


def main():
    preview = "--preview" in sys.argv
    log.info("=" * 70)
    log.info("COUNSELLOR OVERVIEW " + ("PREVIEW (read only)" if preview else "BUILD")
             + f" | results: last {WINDOW_DAYS} days with final results | "
             f"insights: latest {INSIGHT_WINDOW_DAYS} days of calls")
    log.info("=" * 70)

    creds = service_account.Credentials.from_service_account_file(
        CREDENTIALS_JSON_PATH, scopes=SCOPES_READONLY if preview else SCOPES)
    ss = gspread.authorize(creds).open_by_key(SOURCE_SPREADSHEET_ID)

    mdf = load_master(ss)
    if mdf is None:
        log.warning("Master_Call_Intelligence is empty. Nothing to build.")
        return

    today = pd.Timestamp(datetime.now().date())
    ins_start = today + timedelta(days=1) - timedelta(days=INSIGHT_WINDOW_DAYS)
    pending_df = load_recent_pending(mdf["recording_link"], ins_start)
    log.info(f"Master calls: {len(mdf)} | calls in the 15-day buffer used for insights: {len(pending_df)}")

    if preview:
        extract = cached_signals
    else:
        ai_client = genai.Client(vertexai=True, project=creds.project_id,
                                 location=GEMINI_LOCATION, credentials=creds)
        usage_log.instrument(ai_client, "counsellor_overview")
        extract =lambda texts: cs.extract_signals(ai_client, texts)

    out = build_tables(mdf, pending_df, extract, read_hot_leads(ss), read_action_log(ss), today)
    log.info(f"Team average: {out['team_avg']} per 100 | commands tracked: {out['tally']}")

    if preview:
        write_preview(out)
        return

    # --- Counsellor_Overview (remarks archived first) ---
    ws = ensure_tab(ss, OVERVIEW_TAB, OVERVIEW_HEADERS)
    archive_remarks_before_overwrite(ss, ws, id_cols=["Counsellor"], remarks_col="Remarks",
                                     history_tab=REMARKS_HISTORY_TAB,
                                     history_headers=REMARKS_HISTORY_HEADERS)
    rewrite_tab(ss, OVERVIEW_TAB, OVERVIEW_HEADERS, out["overview_rows"])
    log.info(f"{OVERVIEW_TAB}: {len(out['overview_rows'])} counsellors")

    # --- History: one snapshot per counsellor per day (never cleared) ---
    hist_tab = history_tab_name(ss)
    hist_ws = ensure_tab(ss, hist_tab, HISTORY_HEADERS, rows=5000)
    already = {(r[0], r[3]) for r in hist_ws.get_all_values()[1:] if len(r) > 3}
    new_hist = [r for r in out["history_rows"] if (r[0], r[3]) not in already]
    append_rows_safe(hist_ws, [[_cell(v) for v in r] for r in new_hist])
    log.info(f"History: {len(new_hist)} snapshot row(s) added to '{hist_ws.title}'.")

    # --- Action_Log (append only) and Counsellor_Progress ---
    if out["new_log_rows"]:
        log_ws = ensure_tab(ss, ACTION_LOG_TAB, ACTION_LOG_HEADERS, rows=5000)
        append_rows_safe(log_ws, [[_cell(v) for v in r] for r in out["new_log_rows"]])
        log.info(f"{ACTION_LOG_TAB}: {len(out['new_log_rows'])} new command(s) logged.")
    rewrite_tab(ss, PROGRESS_TAB, PROGRESS_HEADERS, out["progress_rows"])
    log.info(f"{PROGRESS_TAB}: {len(out['progress_rows']) - 1} tracked commands.")

    # --- Dashboard and Trends ---
    rewrite_tab(ss, DASHBOARD_TAB, DASHBOARD_HEADERS, out["dashboard_rows"])
    log.info(f"{DASHBOARD_TAB}: {len(out['dashboard_rows'])} counsellors.")
    trend_headers, trend_rows = build_trend_table(mdf)
    rewrite_tab(ss, TRENDS_TAB, trend_headers, trend_rows)
    log.info(f"{TRENDS_TAB}: {len(trend_rows) - 1} counsellors x {TREND_PERIODS} periods.")

    log.info(f"Sheet: {ss.url}")
    log.info("=" * 70)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("COUNSELLOR OVERVIEW BUILD FAILED (unhandled error)")
        raise
