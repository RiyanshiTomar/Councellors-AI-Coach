"""
================================================================================
 DAILY UPDATE  --  ONE command that updates everything
================================================================================
Runs the full existing pipeline, then rebuilds the Parakh dashboard:

    1. run_all.py        -> analyse new recordings, sync ERP, predict pending,
                            rebuild all Google Sheet tabs (the existing daily job)
    2. hod_dashboard.py  -> regenerate parakh.html from the fresh data (no AI cost)

NON-INVASIVE: it only CALLS the existing scripts; it changes none of them. Flags
you pass are forwarded to run_all (e.g. --no-predict, --from counsellor_overview).

    python daily_update.py                 # full update
    python daily_update.py --no-predict    # skip the model step (cheaper/faster)

Schedule this ONE file in Windows Task Scheduler (instead of run_all.py) to keep
the Sheets and the dashboard current every day.
================================================================================
"""
import os
import sys
import subprocess
from datetime import datetime

D = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable


def step(title, args):
    print(f"\n{'='*70}\n>>> {title}\n{'='*70}", flush=True)
    rc = subprocess.run([PY] + args, cwd=D).returncode
    print(f"<<< {title}: {'OK' if rc == 0 else f'FAILED (exit {rc})'}", flush=True)
    return rc


def main():
    t0 = datetime.now()
    print(f"DAILY UPDATE started {t0:%Y-%m-%d %H:%M}")
    passthrough = sys.argv[1:]

    # 1) the existing pipeline (analysis + sheets). Costs money only for NEW calls.
    rc_pipe = step("STEP 1/2  pipeline (run_all.py)", ["run_all.py"] + passthrough)

    # 2) rebuild the dashboard from whatever is now in the DB (always, even if the
    #    pipeline partially failed, so the page still reflects the latest data).
    rc_dash = step("STEP 2/2  dashboard (hod_dashboard.py)", ["hod_dashboard.py"])

    mins = (datetime.now() - t0).total_seconds() / 60
    print(f"\n{'='*70}")
    print(f"DAILY UPDATE done in {mins:.1f} min  |  pipeline: "
          f"{'OK' if rc_pipe == 0 else 'FAILED'}  |  dashboard: {'OK' if rc_dash == 0 else 'FAILED'}")
    print(f"Dashboard file: {os.path.join(D, 'parakh.html')}")
    print("=" * 70)
    sys.exit(1 if (rc_pipe or rc_dash) else 0)


if __name__ == "__main__":
    main()
