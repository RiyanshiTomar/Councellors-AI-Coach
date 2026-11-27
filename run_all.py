"""
================================================================================
 RUN ALL  --  single daily orchestrator
================================================================================
Yeh teenon scripts ko SAHI ORDER mein, ek ke baad ek chalata hai:

    1. intelligence_engine.py      -> nayi recordings analyze, Master sheet
                                      bharo, ERP se conversion sync, pending
                                      (15-din-buffer) calls state DB mein mark
    2. dashboard_builder.py        -> Master se per-week cohort dashboard +
                                      Focus_5 + Detailed_Drop_Analysis
    3. conversion_predictor.py     -> model retrain + validate, past
       (--predict-pending)            predictions ko real outcome se resolve
                                      (learning loop), aur pending calls par
                                      nayi predictions

DESIGN:
- Har step ek ALAG subprocess mein chalta hai, uske apne log file ke saath.
  Ek step fail ho to baaki phir bhi chalte hain (best-effort), aur end mein
  ek clear summary milti hai kaun pass/fail hua.
- Isse tum Task Scheduler / cron mein sirf YEH ek file schedule karo, teen
  alag nahi.

USAGE:
    python run_all.py
    python run_all.py --no-predict     # step 3 skip karo (sirf analyze+dashboard)

Windows Task Scheduler:
    Program/script : <python.exe ka full path>
    Add arguments  : run_all.py
    Start in       : is folder ka full path
================================================================================
"""

import os
import sys
import time
import subprocess
from collections import deque
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PYTHON = sys.executable  # jis python se run_all chala, usi se sab chalao

RUN_LOG = os.path.join(SCRIPT_DIR, "run_all.log")


def log(msg):
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | {msg}"
    print(line, flush=True)
    try:
        with open(RUN_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def run_step(name, args):
    """Ek script subprocess mein chalata hai. Returns True agar exit code 0."""
    log(f">>> START: {name}  ({' '.join(args)})")
    start = time.time()
    try:
        # stderr ko "tee" karte hain: har line turant screen pe bhi dikhti hai
        # (live progress pehle jaisa hi) AUR aakhri kuch lines yaad rakhte hain.
        # Step fail ho to wahi tail run_all.log mein chala jaata hai. Pehle sirf
        # "FAILED" likha aata tha aur asli wajah kahin record nahi hoti thi.
        # (Child scripts ka console logging stderr pe jaata hai, isliye stderr.)
        #
        # IMPORTANT: PYTHONUNBUFFERED=1 + -u flag dono lagaye hain taaki piped
        # stderr pe Python ka fully-buffered output TURANT dikhe. Bina iske agar
        # process crash ho jaata hai toh poori ki poori traceback buffer mein
        # reh jaati hai aur "silent death" lagta hai (2026-09-29 ko aisa hua).
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(
            [PYTHON, "-u"] + args,
            cwd=SCRIPT_DIR,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        tail = deque(maxlen=40)

        import threading

        def _drain(stream, sink_label):
            for line in stream:
                line = line.rstrip()
                print(line, flush=True)
                tail.append(line)

        t_err = threading.Thread(target=_drain, args=(proc.stderr, "err"), daemon=True)
        t_out = threading.Thread(target=_drain, args=(proc.stdout, "out"), daemon=True)
        t_err.start()
        t_out.start()
        proc.wait()
        t_err.join(timeout=2)
        t_out.join(timeout=2)
        ok = proc.returncode == 0
        if not ok:
            log(f"!!! {name} exit code {proc.returncode}")
            if tail:
                log(f"!!! {name} last output before failure:")
                for line in tail:
                    log(f"    | {line}")
    except Exception as e:
        log(f"!!! {name} crashed to launch: {e}")
        ok = False
    elapsed = (time.time() - start) / 60
    status = "OK" if ok else "FAILED"
    log(f"<<< END:   {name}  [{status}] in {elapsed:.1f} min")
    return ok


LOCK_PATH = os.path.join(SCRIPT_DIR, "run_all.lock")
LOCK_STALE_HOURS = 10   # a lock older than this is from a crashed run


def acquire_lock():
    """Only one pipeline at a time. Two overlapping runs writing the same
    sheet is one of the ways counsellors' rows got mixed (Oct 2026)."""
    if os.path.exists(LOCK_PATH):
        age_h = (time.time() - os.path.getmtime(LOCK_PATH)) / 3600
        if age_h < LOCK_STALE_HOURS:
            log(f"!!! Another run started {age_h:.1f} h ago is still marked as running "
                f"({LOCK_PATH}). Not starting. Delete that file only if no run is going.")
            return False
        log(f"Old lock file ({age_h:.1f} h) from a crashed run -- taking over.")
        os.remove(LOCK_PATH)
    with open(LOCK_PATH, "w", encoding="utf-8") as f:
        f.write(f"pid={os.getpid()} started={datetime.now().isoformat()}\n")
    return True


def release_lock():
    try:
        os.remove(LOCK_PATH)
    except OSError:
        pass


def main():
    if not acquire_lock():
        sys.exit(2)
    try:
        _main()
    finally:
        release_lock()


STEP_ORDER = ["intelligence_engine", "erp_resync", "conversion_predictor",
              "counsellor_overview", "student_journey", "objection_playbook", "data_health"]


def _start_step():
    """`python run_all.py --from counsellor_overview` resumes at that step
    (earlier steps are skipped). Useful when a run was stopped half-way:
    finished work is saved, so nothing is paid for twice."""
    if "--from" in sys.argv:
        i = sys.argv.index("--from")
        name = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
        name = name.replace(".py", "")
        if name not in STEP_ORDER:
            log(f"Unknown step '{name}'. Use one of: {', '.join(STEP_ORDER)}")
            sys.exit(2)
        return STEP_ORDER.index(name)
    return 0


def _main():
    skip_predict = "--no-predict" in sys.argv
    first = _start_step()

    def wanted(name):
        if STEP_ORDER.index(name) < first:
            log(f"Skipping {name} (--from {STEP_ORDER[first]}).")
            return False
        return True

    log("=" * 70)
    log("FULL PIPELINE RUN STARTED")
    log("=" * 70)
    overall_start = time.time()

    results = {}

    # Step 1: folder se nayi recordings analyze + ERP sync (Master + state DB)
    if wanted("intelligence_engine"):
        results["intelligence_engine"] = run_step(
            "intelligence_engine", ["intelligence_engine.py"]
        )

    # NOTE: dashboard_builder (purana Sheet-2 week-wise) HATA diya -- woh befaltu
    # AI calls waste karta tha. Ab trends Counsellor_Trends /
    # Counsellor_15Day (Sheet 1) mein aata hai (counsellor_overview se).
    # Chahiye ho to neeche uncomment kar dena:
    # results["dashboard_builder"] = run_step("dashboard_builder", ["dashboard_builder.py"])

    # Step 1b: ERP re-sync -- late-updated conversions ko Master mein correct
    # karo (jo 15-din baad ERP mein aaye, unhe 'Not Converted' se 'Converted'
    # banao) TAAKI predictor sahi label par train ho. Predictor se PEHLE zaroori.
    if wanted("erp_resync"):
        results["erp_resync"] = run_step("erp_resync", ["erp_resync.py"])

    # Step 2: 15-din pending calls predict + model retrain + learning loop
    if skip_predict:
        log("Skipping conversion_predictor (--no-predict).")
    elif wanted("conversion_predictor"):
        results["conversion_predictor"] = run_step(
            "conversion_predictor", ["conversion_predictor.py", "--predict-pending"]
        )

    # Step 3: teen final dashboards refresh (Overview + Dashboard + Trends, Sheet 1)
    if wanted("counsellor_overview"):
        results["counsellor_overview"] = run_step(
            "counsellor_overview", ["counsellor_overview.py"]
        )

    # Step 4: same-number ki saari recordings ko ek student-journey mein jodo
    # (Master + pending predictions se), naya Student_Journey tab (Sheet 1).
    # Sabse aakhir mein -- kyunki yeh Master AUR Conversion_Predictions dono
    # padhta hai, to woh dono pehle taaza ho jaayein.
    if wanted("student_journey"):
        results["student_journey"] = run_step(
            "student_journey", ["student_journey.py"]
        )

    # Step 5: generalized objection playbook -- saare counsellors ke sabse bade
    # objections + unhe successfully tackle karne ka tareeka (Master se), naya
    # Objection_Playbook tab (Sheet 1). Master taaza hone ke baad chalta hai.
    if wanted("objection_playbook"):
        results["objection_playbook"] = run_step(
            "objection_playbook", ["objection_playbook.py"]
        )

    # Step 6: Data_Health tab -- kitni recordings aayi/analyse hui, aur agar
    # kisi insight par shak ho to uski wajah ek nazar me (kam calls? summary
    # missing? phone number nahi tha? model kamzor?). Koi AI call nahi, sirf
    # ginti -- isliye ~10-20 second. SABSE AAKHIR me kyunki ye baaki saare tabs
    # (Master, Predictions, Model_Accuracy_Report) padh kar apna verdict deta hai.
    if wanted("data_health"):
        results["data_health"] = run_step("data_health", ["data_health.py"])

    elapsed = (time.time() - overall_start) / 60
    log("=" * 70)
    log(f"FULL PIPELINE RUN COMPLETE in {elapsed:.1f} min")
    for name, ok in results.items():
        log(f"    {name:.<32} {'OK' if ok else 'FAILED'}")
    log("=" * 70)

    # Agar koi bhi step fail hua to non-zero exit (Task Scheduler mein dikhega).
    if not all(results.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
