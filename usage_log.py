"""
================================================================================
 USAGE LOG  --  how many tokens (and so how much money) every Gemini call uses
================================================================================
One line per Gemini call goes into ai_usage.db: when, which script, what kind of
call, which counsellor and recording (for audio), and the tokens billed:
input, output and THINKING (thinking is billed as output).

Nothing else in the pipeline had to change: each script wraps its Gemini client
once with instrument(), and every call made through that client is recorded.
Logging can never break a run: any problem here is swallowed.

    python usage_report.py             # last 30 days, tokens (and cost if prices are set)
    python usage_report.py --days 7
================================================================================
"""

import os
import time
import sqlite3
import logging

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
USAGE_DB_PATH = os.path.join(SCRIPT_DIR, "ai_usage.db")

log = logging.getLogger("usage_log")

_context = {"counsellor": "", "call_ref": ""}


def set_context(counsellor="", call_ref=""):
    """Tag the next Gemini calls with a counsellor and recording. The pipeline is
    single threaded, so a plain module variable is enough (the audio call itself
    runs on a helper thread, which a thread-local would not reach)."""
    _context["counsellor"] = str(counsellor or "")
    _context["call_ref"] = str(call_ref or "")


def clear_context():
    set_context("", "")


def _connect():
    conn = sqlite3.connect(USAGE_DB_PATH, timeout=10)
    conn.execute("""CREATE TABLE IF NOT EXISTS ai_usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT, script TEXT, task TEXT, model TEXT, counsellor TEXT, call_ref TEXT,
        prompt_tokens INTEGER, audio_tokens INTEGER, output_tokens INTEGER,
        thinking_tokens INTEGER, total_tokens INTEGER)""")
    return conn


def _has_audio(contents):
    try:
        items = contents if isinstance(contents, (list, tuple)) else [contents]
        for item in items:
            parts = getattr(item, "parts", None) or [item]
            for p in parts:
                if getattr(p, "inline_data", None) is not None or getattr(p, "file_data", None) is not None:
                    return True
    except Exception:
        pass
    return False


def _audio_tokens(meta):
    total = 0
    for d in getattr(meta, "prompt_tokens_details", None) or []:
        if "AUDIO" in str(getattr(d, "modality", "")).upper():
            total += int(getattr(d, "token_count", 0) or 0)
    return total


def record(script, response, model, contents=None):
    """Save the usage of one finished call. Never raises."""
    try:
        meta = getattr(response, "usage_metadata", None)
        if meta is None:
            return
        prompt = int(getattr(meta, "prompt_token_count", 0) or 0)
        out = int(getattr(meta, "candidates_token_count", 0) or 0)
        thinking = int(getattr(meta, "thoughts_token_count", 0) or 0)
        total = int(getattr(meta, "total_token_count", 0) or (prompt + out + thinking))
        audio = _has_audio(contents)
        task = "audio_call_analysis" if audio else f"text:{script}"
        who = _context if audio else {"counsellor": "", "call_ref": ""}   # text calls are not tied to one recording
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO ai_usage (ts, script, task, model, counsellor, call_ref, prompt_tokens, "
                "audio_tokens, output_tokens, thinking_tokens, total_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (time.strftime("%Y-%m-%d %H:%M:%S"), script, task, str(model or ""),
                 who["counsellor"], who["call_ref"], prompt, _audio_tokens(meta),
                 out, thinking, total))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # logging must never break a run
        log.debug(f"usage not recorded: {e}")


def instrument(client, script):
    """Record the tokens of every generate_content call made through this client."""
    try:
        models = client.models
        original = models.generate_content
        if getattr(original, "_usage_logged", False):
            return client

        def logged(*args, **kwargs):
            response = original(*args, **kwargs)
            record(script, response, kwargs.get("model"), kwargs.get("contents"))
            return response

        logged._usage_logged = True
        models.generate_content = logged
    except Exception as e:
        log.warning(f"Token logging is off for {script}: {e}")
    return client
