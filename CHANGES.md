# Counsellors-AI: what changed (31 Oct 2026)

## 31 Oct: solid insights, progress tracking, model refit

**Wrong insights found in the live Overview (08 Sep to 07 Oct) and fixed**
- "Offer a demo class and fix its date" was given to 22 of 63 counsellors with "convert one and a half times as often". Our data says the opposite: with students who sounded ready, 26 in 100 joined when a demo was discussed against 41 in 100 when it was not. The rule also pointed at counsellors who offered demos MORE than the team. Demo advice is removed.
- "Why Students Did Not Join" said "No fixed next step was agreed" for 56 of 59 counsellors. That is how every lost call ends, not a reason. Removed. The column now shows only what students said, with counts (for example "Fee or budget (4 of 12)").
- The AI summary added advice that was not in the data (for example telling the best counsellor to "always agree a next step" while "What To Fix" said keep doing what you are doing). The summary is now written by code from the same facts. No AI cost.
- A counsellor with one call showed "100 per 100 calls". Rates now show only from 8 calls.
- Advice for first calls (asking about the student) was also judged on follow-up calls, and weak leads were compared with strong ones. Both are now filtered.

**New rules (insight_engine.py)**: a command appears only if the behaviour is proven in our data in the right direction, the comparison is fair, and the counsellor is clearly behind on enough calls. Commands are direct instructions with the evidence ("19 of 30 first calls went to the pitch without asking about the student") and up to two recordings to listen to. When a counsellor is below the team and no behaviour explains it, the sheet says so and lists two lost calls for a joint listen. Nothing is invented.

**Latest 30 days**: behaviour insights now use the latest 30 days of calls, including calls still inside the 15-day buffer (analysed by the predictor). Results (admissions per 100) still use calls whose result is final.

**Counsellor_Progress (new tab) and Action_Log**: per counsellor and command, how often the behaviour was followed in the earlier period and in the latest period, and whether that is Improved, No clear change or Slipped. Both periods use calls with a final result, so they are written by the same analysis. A TEAM row counts how many improved.

**Conversion model**: the honest test is unchanged (trained on the oldest 80 percent, tested on the newest 20 percent), but the model that scores live leads is now trained again on ALL labelled calls. Model_Accuracy_Report says so.

**Prompts**: the pending-call analysis now asks for the same call description as the Master analysis and must not invent facts. The Master prompt no longer writes "Pitch lacked closing pressure" on every lost call.

**Token log**: `usage_log.py` records the tokens of every Gemini call to `ai_usage.db`; `python usage_report.py` shows per-call tokens by task and per counsellor, and cost once prices are set in `project_config.py`. Failures in logging are swallowed, so a run can never break because of it.

**Cost review (audio is the whole bill)**: every other AI step is already tiny and cached (about 5 journey stories and 1 playbook entry per run; signals and summaries cached; no AI in the Overview any more). Each recording is analysed once: the predictor analyses a call when first seen and the engine reuses that analysis for Master. Calls with no real conversation are about 3 percent and are short, so skipping them saves almost nothing. The one lever left is the hidden "thinking" tokens, which were uncapped on audio analysis. `AUDIO_THINKING_BUDGET = 1024` in `project_config.py` now caps them (None restores the old behaviour). Check `python usage_report.py` before and after.

**Duplicate uploads no longer paid for twice**: the same recording sitting in Drive twice (same counsellor, name and size) was analysed twice, 177 repeats in 4,103 logged analyses. The engine now reuses the first analysis within a run. Not yet done for the predictor's pending analysis (39 of 685 are extra copies), because the state DB does not store file size.

**Where the money goes (measured 1 Nov)**: 97 percent of input tokens are audio; the average call is 15.4 minutes (about 30,000 tokens); thinking is under 1,000 tokens per call. Call length and price per audio token decide the cost, not the prompt.

**Preview**: `python counsellor_overview.py --preview` writes `insights_preview.txt` and touches nothing.

---

# Counsellors-AI: what changed (6 Oct 2026)

## Is old data safe?
- **Master_Call_Intelligence is never cleared or re-analysed.** New calls are only added at the end. A row is changed only after the code re-checks that it holds the same recording.
- Report tabs (Overview, Dashboard, Trends, Predictions, Playbook, Journey, Data_Health) are rebuilt from Master on every run, as before.
- Your Remarks are saved to a history tab before a rebuild. The Overview history tab keeps one snapshot per day.
- Old tabs the new code no longer writes (Conversion_Insights, Performance_Dashboard, the old Hinglish history) are left untouched. Delete them yourself if you don't need them.
- Rows that are already mixed stay mixed until you run `repair_master.py --apply`. Run it once, before the first daily run.

## How to install
1. Copy every file from the zip **over** your current folder.
2. Keep `pipeline_state.db`, all `*_cache.json` files and your key JSON. Nothing gets re-analysed.
3. Run `pip install -r requirements.txt` once.
4. Run the one-time repair (no AI cost):
   - `python repair_master.py` checks only and writes `master_repair_report.csv`. Look at it.
   - `python repair_master.py --apply` fixes the rows. Run it when nothing else is running.
5. Then run `python run_all.py` as usual.

## 0. What your sheet showed (checked on 6 Oct, read only)
- **Master_Call_Intelligence is clean.** All 3,788 rows that have a local copy are under the right counsellor. Problems found: 4 duplicate rows (Jyoti Kumari, rows 2641 to 2645) and 110 analysed calls that are not in the sheet.
- **The Amita / Rizu mix-up was in Counsellor_Overview only.** Columns A to T (name, calls, lifetime numbers) had been sorted by Lifetime Calls, while columns U onward (insights, actions) were not sorted. So every row's left half and right half belonged to different counsellors. This is what happens when only part of the table is selected and sorted in Google Sheets. It is the same in all three copies you sent, and no script sorts the sheet.
- **Fix:** every run now rebuilds the whole tab with complete rows, freezes the header, and puts a filter on the full width. Sorting from the header's filter button always moves whole rows.

## 1. Counsellor data mix-up (fixed)
- **Cause:** Master rows were updated by a row number read hours earlier. When rows moved (the crash at 10:12 today, then the re-run at 10:51), updates landed on another counsellor's row. ERP resync had the same problem.
- **Fix:** new `sheet_safety.py`. Before every write it re-reads the sheet, finds the row by recording link, and only writes if that row still holds the same file. New rows are always inserted at the end.
- `erp_resync.py` checks link and phone again just before writing.
- `run_all.py` refuses to start if another run is going.
- `repair_master.py` fixes rows already mixed or duplicated, from the clean copy in your local DB. It never marks a converted student as not converted on its own; those go in the report for you to check. Analysed calls missing from the sheet are only listed; add them with `--add-missing` if they were not deleted on purpose.

## 2. One name per counsellor
`counsellor_names.py` merges variants: "Lina" and "Lina Mondal", "PREETI BARKHANE", "kajal sharma", extra spaces. Add more names there if needed.

## 3. Counsellor Overview (rebuilt, plain English, 13 columns instead of 21)
Columns: Counsellor | Period | Calls | Admissions | Admissions per 100 Calls | Team Average per 100 Calls | Trend | What's Working | What To Fix (most important first) | Why Students Did Not Join | Hot Leads To Call Now | Summary | Remarks
- Covers 30 days of calls that ended 15 days ago, so every result is final. The trend compares it with the 30 days before.
- No % or "pts". "What To Fix" gives up to 3 numbered commands, e.g. "1. End every call with a fixed next step: a day and time for the visit, demo or payment. Calls where this happens convert nearly three times as often."
- Counsellors with too few calls get no actions, so nothing is guessed.
- One AI summary per counsellor, cached. It is only regenerated when that counsellor's numbers change.
- **Counsellor_Dashboard** (8 columns): all-time calls, admissions, per 100, last 30 days, latest call, trend, top thing to fix.
- **Counsellor_Trends** (new, replaces Counsellor_Weekly): the full month-by-month trend lives here. The Overview keeps only a one-word Trend. One row per counsellor, plus a TEAM row on top. Columns: Counsellor, Trend, then admissions per 100 calls for each of the last 6 thirty-day periods (oldest on the left), then calls in the latest period. A cell is blank when there were fewer than 5 calls, so small numbers don't mislead.
- Old tabs the new code no longer writes (Counsellor_Weekly, Counsellor_15Day) keep their last data. Delete them when you are happy with the new tabs.

## 4. Conversion prediction (honest + learning, 11 columns instead of 22)
Columns: Counsellor Name | File Name | Recording Link | Call Date | Days Left To Convert | Follow-Up Priority | What To Do | Main Objection | Why It May Not Convert | What To Say Next | Remarks
- **Accuracy so far** (2,887 calls with a known result): the old Yes/No was right 49.6 times out of 100, while saying "No" to everyone would be right 75.7 times. So the Yes/No is removed.
- **The ranking does work:** of the leads it ranked High, 33 in 100 joined. Medium: 27 in 100. Low: 20 in 100. That's why counsellors now see High / Medium / Low (top 20%, next 30%, rest) with a clear "What To Do".
- **Learning loop:** every prediction is saved with what the model saw. Once 300 of those calls have a final result (40+ admissions), it retrains on real outcomes. Accuracy is reported in Sheet 2 (Model_Accuracy_Report), not shown to counsellors.
- **Bug fixed:** since 5 Oct, new calls inside the 15-day window weren't analysed. Now each is analysed once and reused later, with no double cost.
- The Conversion_Insights tab is retired (it repeated the Overview).

## 4b. Better analysis from now on (old analyses stay as they are)
- Each new call is judged only on its own recording. Before, the AI was shown the previous call's "drop-off" text for that counsellor, which nudged it to find the same fault again.
- Objection_Playbook keeps the 25 most common objections, not 259.
- Conversion_Predictions shows the short objection category (e.g. "Price / Discount Concern"). A call's Drive date is saved once and reused, not looked up on every run.

## 4c. No more stuck runs (7 Oct)
- On 7 Oct a run sat for 25+ minutes on one recording because the AI request never returned. Every recording analysis now has a hard 4-minute limit (`ai_limits.py`). A stuck recording is skipped and tried again on the next run; it is never marked as done.
- `.mp4` and `.aac` recordings are now sent to the AI with the right audio type.
- `python run_all.py --from <step>` resumes a stopped run at that step, so finished steps are not run again.

## 5. Cost
- No old calls are re-analysed.
- Overview summaries, objection playbook and journey notes are cached.
- Pending calls are analysed once only.

## 6. Language, Excel and reuse
- All prompts and every sheet tab are in English, including Data_Health, Objection_Playbook and Student_Journey headers.
- Every tab is a clean table: one header row, no merged cells, so File > Download > .xlsx works directly.
- `project_config.py` holds all IDs and the business description. To use this for another category, copy the folder and edit only that file.

## Not changed / open
- "Akriti Singh" and "Akriti Arun Singh" are kept separate until confirmed.
- Removed unused files: `_diag.py`, `dashboard_builder.py`.
