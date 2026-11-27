# Counsellor Call Intelligence

This tool analyses counsellors' sales calls, matches them with ERP admissions, and writes coaching to Google Sheets.

## Setup (once)

```bash
pip install -r requirements.txt
```

1. Put the service-account key file (`top-geography-...json`) in this folder.
   **It is a password. Never share it or put it in a zip.**
2. Copy these files **over your existing folder**. Keep your existing data files:
   `pipeline_state.db` and all the `*_cache.json` files. They hold every past analysis, so nothing is paid for twice.
3. Check `project_config.py`. Sheet IDs, the Drive folder and the business rules are all set there.

## Daily run

```bash
python run_all.py
```

The steps run in this order:

1. `intelligence_engine.py` analyses new recordings, adds them to Master and updates ERP status.
2. `erp_resync.py` changes "Not Converted" to Converted when ERP shows the student joined later.
3. `conversion_predictor.py --predict-pending` builds the follow-up list for calls still inside the 15-day window.
4. `counsellor_overview.py` builds Counsellor_Overview, Counsellor_Dashboard and Counsellor_Trends.
5. `student_journey.py`, `objection_playbook.py` and `data_health.py` run last.

**If a run is stopped half-way** (Ctrl+C, laptop shut), nothing is lost: finished analyses are saved. Restart from the step it stopped at, e.g. `python run_all.py --from conversion_predictor`. Steps in order: intelligence_engine, erp_resync, conversion_predictor, counsellor_overview, student_journey, objection_playbook, data_health.

**Never run two copies at the same time.** Don't sort or delete rows in `Master_Call_Intelligence` while a run is going. If you want a sorted view, use a filter view.
In the report tabs, sort only with the filter button in the header row. Never select some columns and sort them: that splits rows apart (this caused the 6 Oct Overview mix-up).

## One-time repair after the 6 Oct mix-up

```bash
python repair_master.py           # check only: writes master_repair_report.csv
python repair_master.py --apply   # fix the rows (no AI calls)
python repair_master.py --apply --add-missing   # also re-add analysed calls missing from Master
```

## Tabs (Sheet 1)

| Tab | What it shows |
|---|---|
| Master_Call_Intelligence | Every analysed call (append only, never re-analysed) |
| Counsellor_Overview | One row per counsellor. Results from the last 30 days of calls with a final result. Insights from the latest 30 days of calls. Standing, trend, what's working, up to 3 commands with evidence, recordings to review, why students did not join, summary |
| Counsellor_Progress | The tab to watch: did the counsellor change what we told them to change? Earlier period against latest period, per command, plus a TEAM row |
| Action_Log | Append-only record of which command was given to whom, and when |
| Counsellor_Dashboard | All-time view per counsellor: recordings, calls analysed, admissions, latest call, standing, top action |
| Counsellor_Trends | One row per counsellor: admissions per 100 calls in each of the last 6 thirty-day periods, plus the trend |
| Counsellor_Overview_History | Daily snapshot of the Overview, never cleared (`_v2` tab if your old history was in the old format) |
| Conversion_Predictions | Calls inside the 15-day window, ranked by Follow-Up Priority |
| Student_Journey, Objection_Playbook, Data_Health | Supporting tabs |

Sheet 2 holds `Model_Accuracy_Report`, `Prediction_Tracking` and `Model_Test_Predictions`.

## What does a Gemini call cost?

Every Gemini call now saves its tokens (input, audio, output, thinking) to `ai_usage.db`, tagged with the counsellor and recording for audio calls. Nothing is re-analysed to get this; it starts with the next run.

```bash
python usage_report.py --days 30
```

Shows calls and tokens per call by task, and per counsellor. To see rupees too, enter the model's prices from Google's Vertex AI pricing page in `project_config.py` (`TOKEN_PRICE_PER_MILLION`). They are empty on purpose. Billing labels: this tool is `app=counsellors-ai`, the question generator is `app=gew-qbg`.

## Check the insights before they go out

```bash
python counsellor_overview.py --preview
```

Reads the sheet and writes nothing, with no AI cost. It saves `insights_preview.txt` with every counsellor's row and the Progress tab, so you can read all of it first.

## When is a command shown?

All of these must hold (rules in `insight_engine.py`, re-checked on every run):

1. The behaviour moves conversion in our own data, in the direction the command assumes. Today five pass: fix a day and time, ask about the student first, recommend one batch, answer every concern, do not read out features. "Offer a demo" fails (calls with a demo discussion convert less), so it is never given.
2. The comparison is fair: only students who sounded ready, only calls where the behaviour applies (discovery questions only on first calls), and only against the team's results on the same kind of call summary.
3. The counsellor is clearly behind the team (10+ points, statistically clear), with 10+ calls and at least 5 missed calls in the last 30 days.

If nothing qualifies the sheet says so. The summary is written by code from these facts, not by AI.

## Business rules

- **15-day rule.** If a call's phone number isn't in ERP 15 days after the call, it counts as Not Converted. If ERP shows it later, `erp_resync.py` corrects it.
- **Overview window.** The Overview covers 30 days of calls that ended 15 days ago, so every call in it has a final result. Newer calls appear as "Calls Awaiting Result".
- **One name per counsellor.** Add old or short names to `counsellor_names.py`.

## Using it for another exam category

Copy the folder, then edit only `project_config.py`: Drive folder, ERP sheet, output sheets, and the business description used in AI prompts.

## Tests

```bash
python -m unittest discover -s tests
```
