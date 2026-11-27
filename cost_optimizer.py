"""
================================================================================
 COST OPTIMIZER (measurement)  --  how much can silence-trimming save?
================================================================================
NEW, NON-INVASIVE. Read-only. It downloads a small SAMPLE of recordings from the
Drive folder, measures how much of each is dead air / ringing / hold silence
(which Gemini still bills, because audio is priced by DURATION), and reports the
realistic saving if we trimmed that silence BEFORE sending to the model.

It touches no existing script, writes nothing to Drive or Sheets, makes NO AI
calls. Trimming silence removes no conversation, so insight quality is unchanged.

    python cost_optimizer.py              # sample ~15 recordings and report
    python cost_optimizer.py --n 30       # bigger sample

Needs ffmpeg + ffprobe on PATH (present on this machine).
================================================================================
"""
import os
import re
import io
import sys
import subprocess
import tempfile
import random

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

from project_config import CREDENTIALS_JSON_PATH

MAIN_FOLDER_ID = __import__("project_config").MAIN_FOLDER_ID

# silence detection: a gap of >=0.8s quieter than -30dB counts as dead air.
# When trimming we would keep 0.30s of each gap so speech never sounds clipped.
NOISE = "-30dB"
MIN_SIL = 0.8
KEEP = 0.30
AUDIO_TOKENS_PER_SEC = 32          # Gemini bills audio at ~32 tokens/second
# assumed Gemini 2.5 Flash prices (edit project_config to make these official)
PRICE_AUDIO_IN = 1.00              # $/1M audio tokens
INR = 83.0


def drive():
    creds = service_account.Credentials.from_service_account_file(
        CREDENTIALS_JSON_PATH, scopes=["https://www.googleapis.com/auth/drive.readonly"])
    return build("drive", "v3", credentials=creds)


FOLDER_MT = "application/vnd.google-apps.folder"
SHORTCUT_MT = "application/vnd.google-apps.shortcut"
FIELDS = ("files(id,name,size,createdTime,mimeType,"
          "shortcutDetails(targetId,targetMimeType))")


def list_folders(svc, fid):
    q = f"'{fid}' in parents and mimeType='{FOLDER_MT}' and trashed=false"
    return svc.files().list(q=q, fields="files(id,name)", pageSize=200).execute().get("files", [])


def _children(svc, fid):
    q = f"'{fid}' in parents and trashed=false"
    return svc.files().list(q=q, fields=FIELDS, orderBy="createdTime desc",
                            pageSize=100).execute().get("files", [])


def _is_audio_mt(mt):
    return (mt or "").startswith("audio/")


def collect_audio(svc, fid, need, depth=0):
    """Real audio files under a folder: resolves shortcuts (recordings are stored
    as date-named shortcuts) and recurses into date subfolders. Returns dicts with
    a downloadable id in 'dlid'."""
    out = []
    for f in _children(svc, fid):
        if len(out) >= need:
            break
        mt = f.get("mimeType", "")
        name = f.get("name", "")
        if mt == SHORTCUT_MT:
            sd = f.get("shortcutDetails") or {}
            if _is_audio_mt(sd.get("targetMimeType")):
                out.append({"name": name, "dlid": sd.get("targetId"), "size": f.get("size", 0)})
        elif _is_audio_mt(mt) or name.lower().endswith((".mp3", ".m4a", ".wav", ".ogg")):
            out.append({"name": name, "dlid": f["id"], "size": f.get("size", 0)})
        elif mt == FOLDER_MT and depth < 3:
            out.extend(collect_audio(svc, f["id"], need - len(out), depth + 1))
    return out[:need]


def download(svc, fid, path):
    req = svc.files().get_media(fileId=fid)
    with open(path, "wb") as fh:
        dl = MediaIoBaseDownload(fh, req)
        done = False
        while not done:
            _, done = dl.next_chunk()


def measure(path):
    """Returns (duration_sec, total_silence_sec, trimmable_sec, n_gaps)."""
    dur = float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path], text=True).strip() or 0)
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", path,
         "-af", f"silencedetect=noise={NOISE}:d={MIN_SIL}", "-f", "null", "-"],
        stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True).stderr
    sils = [float(x) for x in re.findall(r"silence_duration: ([0-9.]+)", out)]
    total_sil = sum(sils)
    trimmable = sum(max(0.0, s - KEEP) for s in sils)   # keep 0.3s per gap
    return dur, total_sil, trimmable, len(sils)


def main():
    n = 15
    if "--n" in sys.argv:
        n = int(sys.argv[sys.argv.index("--n") + 1])
    svc = drive()
    folders = list_folders(svc, MAIN_FOLDER_ID)
    random.shuffle(folders)
    tmp = tempfile.mkdtemp(prefix="costopt_")
    print(f"Sampling up to {n} recordings from {len(folders)} counsellor folders...\n")

    rows, got = [], 0
    for fol in folders:
        if got >= n:
            break
        files = collect_audio(svc, fol["id"], 3)
        for f in files:
            if got >= n:
                break
            if not f.get("dlid"):
                continue
            size_mb = int(f.get("size", 0)) / 1e6 if f.get("size") else 0
            if size_mb > 30:        # skip unusually large files for a quick sample
                continue
            local = os.path.join(tmp, re.sub(r"[^A-Za-z0-9._-]", "_", f["name"])[-60:] or "a.mp3")
            try:
                download(svc, f["dlid"], local)
                dur, sil, trim, gaps = measure(local)
                if dur <= 0:
                    continue
                rows.append((f["name"][:34], dur, sil, trim, gaps))
                got += 1
                print(f"  [{got:2d}] {f['name'][:34]:34s} {dur/60:5.1f} min | "
                      f"silence {sil/60:4.1f} min ({100*sil/dur:4.1f}%) | trimmable {100*trim/dur:4.1f}%")
            except Exception as e:
                print(f"   ! skip {f['name'][:30]}: {e}")
            finally:
                try:
                    os.remove(local)
                except OSError:
                    pass

    if not rows:
        print("No recordings could be sampled.")
        return

    tot_dur = sum(r[1] for r in rows)
    tot_sil = sum(r[2] for r in rows)
    tot_trim = sum(r[3] for r in rows)
    sil_pct = 100 * tot_sil / tot_dur
    trim_pct = 100 * tot_trim / tot_dur

    # cost projection on the real per-call average (~21,216 audio tokens, ~11 min)
    avg_min = tot_dur / len(rows) / 60
    cur_tokens = AUDIO_TOKENS_PER_SEC * (tot_dur / len(rows))
    cur_cost_inr = cur_tokens * PRICE_AUDIO_IN / 1e6 * INR
    saved_inr = cur_cost_inr * trim_pct / 100

    print("\n" + "=" * 64)
    print(f"SAMPLE: {len(rows)} recordings, avg {avg_min:.1f} min")
    print(f"  Dead air (silence >= {MIN_SIL}s):     {sil_pct:5.1f}% of audio")
    print(f"  Safely trimmable (keep {KEEP}s/gap): {trim_pct:5.1f}% of audio")
    print("-" * 64)
    print(f"  Audio cost / call now (est):   ~Rs {cur_cost_inr:.2f}")
    print(f"  After trimming (est):          ~Rs {cur_cost_inr - saved_inr:.2f}  "
          f"(save ~{trim_pct:.0f}%, ~Rs {saved_inr:.2f}/call)")
    print(f"  At 500 calls/day:              save ~Rs {saved_inr*500:,.0f}/day")
    print("=" * 64)
    print("Note: trimming removes only non-speech, so insight quality is unchanged.")


if __name__ == "__main__":
    main()
