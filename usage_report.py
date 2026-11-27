"""
Token and cost report from ai_usage.db (written by usage_log.py).

    python usage_report.py              # last 30 days
    python usage_report.py --days 7

Cost is shown only when you fill in the prices in project_config.py
(TOKEN_PRICE_PER_MILLION). Take them from Google's Vertex AI pricing page for
the model in use; they are left empty so the report never shows a made-up price.
"""

import os
import sys
import sqlite3
from datetime import datetime, timedelta

import project_config as cfg

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_usage.db")


def price_per_million(model, kind):
    prices = getattr(cfg, "TOKEN_PRICE_PER_MILLION", {}) or {}
    row = prices.get(model) or prices.get("default") or {}
    v = row.get(kind)
    if v is None and kind == "audio_input":
        v = row.get("input")
    return v


def cost_of(model, prompt, audio, out, thinking):
    p_in, p_audio, p_out = (price_per_million(model, k) for k in ("input", "audio_input", "output"))
    if p_in is None or p_out is None:
        return None
    text_in = max(prompt - audio, 0)
    return (text_in * p_in + audio * (p_audio if p_audio is not None else p_in)
            + (out + thinking) * p_out) / 1_000_000


def main():
    days = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 30
    if not os.path.exists(DB):
        print("No usage recorded yet. It starts with the next run.")
        return
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = conn.execute("""SELECT task, model, COUNT(*), SUM(prompt_tokens), SUM(audio_tokens),
                                  SUM(output_tokens), SUM(thinking_tokens)
                           FROM ai_usage WHERE ts >= ? GROUP BY task, model ORDER BY 3 DESC""",
                        (since,)).fetchall()
    cur = getattr(cfg, "TOKEN_PRICE_CURRENCY", "")
    print(f"Gemini usage since {since}\n")
    head = f"{'task':34} {'calls':>6} {'in/call':>9} {'out/call':>9} {'think/call':>11}"
    print(head + (f" {'cost/call ' + cur:>14} {'total ' + cur:>12}" if cur else ""))
    grand = 0.0
    priced = True
    for task, model, n, p, a, o, t in rows:
        line = f"{task[:34]:34} {n:>6} {p // n:>9} {o // n:>9} {t // n:>11}"
        c = cost_of(model, p, a, o, t)
        if c is None:
            priced = False
        else:
            grand += c
            line += f" {c / n:>14.3f} {c:>12.2f}"
        print(line)
    if priced and rows:
        print(f"\nTotal in this period: {grand:,.2f} {cur}")
    elif rows:
        print("\nSet TOKEN_PRICE_PER_MILLION in project_config.py to see the cost.")
    print("\nPer counsellor, audio analyses only:")
    for name, n, p, o, t in conn.execute("""SELECT counsellor, COUNT(*), SUM(prompt_tokens), SUM(output_tokens),
                                                   SUM(thinking_tokens)
                                            FROM ai_usage WHERE ts >= ? AND task = 'audio_call_analysis'
                                              AND counsellor <> '' GROUP BY counsellor ORDER BY 2 DESC LIMIT 15""",
                                         (since,)):
        print(f"  {name:28} {n:>5} calls, {p // n:>7} tokens in, {o // n:>6} out, {t // n:>6} thinking per call")
    conn.close()


if __name__ == "__main__":
    main()
