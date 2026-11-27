"""
================================================================================
 SPEED-UP A/B TEST  --  does analysing audio at 1.25x hurt insight quality?
================================================================================
NEW, NON-INVASIVE experiment. It does NOT change the pipeline. It samples a few
real recordings and, for each, runs the SAME analysis the pipeline runs, twice:
  A) on the original audio
  B) on the same audio sped up to 1.25x (ffmpeg 'atempo' -> faster but SAME pitch)
Speeding up cuts audio DURATION ~20%, so ~20% fewer audio tokens = ~20% cheaper.
The only question is whether the model still understands the call as well. This
script lays both results side by side so you can judge, and flags score drift.

    python speedup_ab.py            # 8 calls (16 analyses, ~Rs 30-50 of AI calls)
    python speedup_ab.py --n 5

Output: speedup_ab_report.html (open in a browser). Makes real AI calls.
================================================================================
"""
import os
import re
import sys
import html
import json
import time
import tempfile
import subprocess

import intelligence_engine as ie
from cost_optimizer import collect_audio

SPEED = 1.25
AUDIO_TOKENS_PER_SEC = 32
PRICE_AUDIO_IN = 1.00      # $/1M audio tokens (assumed Flash price)
INR = 83.0

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(SCRIPT_DIR, "speedup_ab_report.html")

SCORE_FIELDS = ["objection_handling_score", "closing_skill_score", "overall_pitch_score"]
TEXT_FIELDS = ["student_persona", "core_resistance", "admission_attribution",
               "counsellor_winning_strike", "the_drop_off_leakage",
               "next_action_playbook", "huddle_script"]


def ffdur(path):
    try:
        return float(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path], text=True).strip() or 0)
    except Exception:
        return 0.0


def make_fast(src, dst):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-i", src, "-filter:a", f"atempo={SPEED}", dst],
                   check=True)


def num(v):
    try:
        return float(v)
    except Exception:
        return None


def run():
    n = 8
    if "--n" in sys.argv:
        n = int(sys.argv[sys.argv.index("--n") + 1])

    print("Initialising Vertex AI + Drive (same services the pipeline uses)...")
    _g, drive, ai_client, gcs_bucket = ie.init_enterprise_services()

    # collect a sample across counsellor folders
    folders = drive.files().list(
        q=f"'{ie.MAIN_FOLDER_ID}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false",
        fields="files(id,name)", pageSize=200).execute().get("files", [])
    import random
    random.shuffle(folders)
    samples = []
    for fol in folders:
        if len(samples) >= n:
            break
        for a in collect_audio(drive, fol["id"], 2):
            if a.get("dlid") and int(a.get("size", 0) or 0) < 30e6:
                samples.append((fol["name"], a))
                if len(samples) >= n:
                    break

    tmp = tempfile.mkdtemp(prefix="ab_")
    results = []
    for i, (counsellor, a) in enumerate(samples, 1):
        name = a["name"]
        print(f"\n[{i}/{len(samples)}] {counsellor} :: {name}")
        try:
            raw = ie.download_drive_file(drive, a["dlid"], name)
            mime = ie.resolve_mime_type(name)
            ext = (name.rsplit(".", 1)[-1] if "." in name else "mp3").lower()
            orig = os.path.join(tmp, f"o{i}.{ext}")
            fast = os.path.join(tmp, f"f{i}.{ext}")
            with open(orig, "wb") as fh:
                fh.write(raw)
            make_fast(orig, fast)
            d0, d1 = ffdur(orig), ffdur(fast)
            with open(fast, "rb") as fh:
                raw_fast = fh.read()

            print("   analysing original...")
            A = ie.analyze_call_recording(ai_client, gcs_bucket, raw, mime, name, counsellor, "", [])
            print("   analysing 1.25x...")
            B = ie.analyze_call_recording(ai_client, gcs_bucket, raw_fast, mime, name + ".fast", counsellor, "", [])

            results.append({"counsellor": counsellor, "name": name,
                            "dur0": d0, "dur1": d1, "A": A, "B": B})
            print(f"   OK  ({d0/60:.1f} min -> {d1/60:.1f} min)")
        except Exception as e:
            print(f"   ! skip: {str(e)[:160]}")
        finally:
            for p in (orig if 'orig' in dir() else None, fast if 'fast' in dir() else None):
                try:
                    if p:
                        os.remove(p)
                except OSError:
                    pass

    if not results:
        print("No calls completed.")
        sys.exit(1)

    build_report(results)
    print(f"\nWrote {OUT}")


def build_report(results):
    # aggregate score drift + cost
    drifts = {f: [] for f in SCORE_FIELDS}
    tot_tok0 = tot_tok1 = 0
    for r in results:
        tot_tok0 += AUDIO_TOKENS_PER_SEC * r["dur0"]
        tot_tok1 += AUDIO_TOKENS_PER_SEC * r["dur1"]
        for f in SCORE_FIELDS:
            a, b = num(r["A"].get(f)), num(r["B"].get(f))
            if a is not None and b is not None:
                drifts[f].append(abs(a - b))
    avg_drift = {f: (round(sum(v) / len(v), 2) if v else None) for f, v in drifts.items()}
    within1 = sum(1 for f in SCORE_FIELDS for v in drifts[f] if v <= 1.0)
    total_scores = sum(len(drifts[f]) for f in SCORE_FIELDS)
    saving_pct = round(100 * (tot_tok0 - tot_tok1) / tot_tok0) if tot_tok0 else 0
    cost0 = tot_tok0 / len(results) * PRICE_AUDIO_IN / 1e6 * INR
    cost1 = tot_tok1 / len(results) * PRICE_AUDIO_IN / 1e6 * INR

    def esc(x):
        return html.escape("" if x is None else str(x))

    def cell(a, b):
        same = (str(a).strip() == str(b).strip())
        return a, b, same

    rows = ""
    for r in results:
        A, B = r["A"], r["B"]
        sc = ""
        for f in SCORE_FIELDS:
            av, bv = num(A.get(f)), num(B.get(f))
            dd = (abs(av - bv) if av is not None and bv is not None else None)
            col = "#15803d" if (dd is not None and dd <= 1.0) else "#b91c1c"
            sc += (f"<tr><td>{esc(f.replace('_',' '))}</td><td>{esc(A.get(f))}</td>"
                   f"<td>{esc(B.get(f))}</td><td style='color:{col};font-weight:700'>"
                   f"{'' if dd is None else ('%.1f'%dd)}</td></tr>")
        tx = ""
        for f in TEXT_FIELDS:
            tx += (f"<tr><td class='k'>{esc(f.replace('_',' '))}</td>"
                   f"<td>{esc(A.get(f))}</td><td>{esc(B.get(f))}</td></tr>")
        rows += f"""<div class="call">
          <h3>{esc(r['counsellor'])} &mdash; {esc(r['name'])}
            <span class="dur">{r['dur0']/60:.1f} min &rarr; {r['dur1']/60:.1f} min (1.25x)</span></h3>
          <table class="scores"><thead><tr><th>Score</th><th>Normal</th><th>1.25x</th><th>|&Delta;|</th></tr></thead><tbody>{sc}</tbody></table>
          <table class="txt"><thead><tr><th>Field</th><th>Normal</th><th>1.25x (faster)</th></tr></thead><tbody>{tx}</tbody></table>
        </div>"""

    drift_line = " &middot; ".join(
        f"{f.split('_')[0]} {('%.2f'%avg_drift[f]) if avg_drift[f] is not None else '-'}" for f in SCORE_FIELDS)
    verdict = ("Scores held (avg drift small) &mdash; 1.25x looks safe."
               if all((avg_drift[f] or 0) <= 1.0 for f in SCORE_FIELDS)
               else "Some scores drifted &mdash; read the fields before rolling out.")

    doc = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Speed-up A/B</title>
<style>
body{{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;background:#f5f6fa;color:#1f2937;margin:0;padding:22px;font-size:14px}}
h1{{font-size:20px}} .sum{{background:#fff;border:1px solid #e6e9f0;border-radius:12px;padding:16px 18px;margin-bottom:18px}}
.big{{font-size:26px;font-weight:700}} .good{{color:#15803d}} .warn{{color:#b45309}}
.call{{background:#fff;border:1px solid #e6e9f0;border-radius:12px;padding:16px 18px;margin-bottom:16px}}
.call h3{{margin:0 0 10px;font-size:15px}} .dur{{color:#6b7280;font-weight:400;font-size:12px}}
table{{width:100%;border-collapse:collapse;margin:8px 0;font-size:12.5px}}
th,td{{border:1px solid #eef0f5;padding:7px 9px;text-align:left;vertical-align:top}}
th{{background:#fafbff;color:#6b7280;font-size:11px;text-transform:uppercase;letter-spacing:.3px}}
.scores td{{text-align:center}} .scores td:first-child{{text-align:left}}
.txt td{{width:44%}} .txt td.k{{width:12%;color:#6b7280;font-weight:600;text-transform:capitalize}}
</style></head><body>
<h1>Speed-up A/B &mdash; normal vs 1.25x</h1>
<div class="sum">
  <div class="big">~{saving_pct}% cheaper</div>
  <div>Audio cost/call: ~Rs {cost0:.2f} &rarr; ~Rs {cost1:.2f} at 1.25x. Based on {len(results)} calls.</div>
  <div style="margin-top:8px">Average score drift (0 = identical): <b>{drift_line}</b> &middot;
     {within1}/{total_scores} scores within 1.0 point.</div>
  <div style="margin-top:6px" class="{'good' if 'safe' in verdict else 'warn'}"><b>{verdict}</b></div>
  <div style="margin-top:6px;color:#6b7280;font-size:12px">Read the text fields below: if the leakage, coaching and huddle script say the same thing, quality held.</div>
</div>
{rows}
</body></html>"""
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(doc)


if __name__ == "__main__":
    run()
