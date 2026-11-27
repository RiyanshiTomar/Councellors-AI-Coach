"""
================================================================================
 PROJECT CONFIG  --  the only file to edit when this tool is used elsewhere
================================================================================
To run this for another exam category (or another business unit), copy the
folder and change the values below. No other file needs to change.
"""

# --- Google resources ---------------------------------------------------------
CREDENTIALS_JSON_PATH = "top-geography-499806-m4-e44d5500cec4.json"

# Drive folder that holds one sub-folder per counsellor (folder name = counsellor)
MAIN_FOLDER_ID = "1UwzHH2IW-i_WfgchldK2MSMMyDMq5YZL"

# ERP sheet: a phone number here means the student joined (converted)
ERP_SPREADSHEET_URL = "https://docs.google.com/spreadsheets/d/1ywkVqD_iH8rTV_ZWYqkzzjqODHgtub11QgTqplZtuNU/edit"
ERP_WORKSHEET = "ERP_Admission"

# Sheet 1: Master_Call_Intelligence, Counsellor_Overview, Counsellor_Dashboard,
#          Conversion_Predictions, Student_Journey, Objection_Playbook ...
SOURCE_SPREADSHEET_ID = "1VjL_JyjdxkN0m-ZMOybP_GhcAoZODqJOGY5RVQtIKEg"
# Sheet 2: model accuracy report + prediction tracking (technical tabs)
DASHBOARD_SPREADSHEET_ID = "1z9r_E_smeGNSDLOcZhTuwDPCsrdAsJRKWWPGFCm2t40"

# --- Business context (goes into every AI prompt) -----------------------------
CATEGORY_NAME = "Government Exam Wallah"
BUSINESS_CONTEXT = (
    "an Indian offline coaching institute that prepares students for "
    "government exams (SSC, Banking, Railways and similar)"
)
FACTS_GUARDRAIL = (
    "FACTUAL GUARDRAIL (do not force this into your answer): coaching is mainly "
    "OFFLINE (classroom). Students also get an online course with it. The only thing "
    "NOT provided is recorded lectures of the offline classes. Use these facts only to "
    "avoid saying anything false; base every insight only on what was discussed."
)

# --- Business rules -----------------------------------------------------------
# A call's outcome is final this many days after the call: if the phone number
# is not in ERP by then, the call counts as Not Converted. If ERP shows it
# later, erp_resync.py corrects it to Converted.
MATURITY_DAYS = 15

# Counsellor Overview looks at the last 30 days of calls whose result is final
# (i.e. calls made between 45 and 15 days ago), and compares with the 30 days
# before that for the trend.
OVERVIEW_WINDOW_DAYS = 30

# All AI text in the sheets is written in this language.
OUTPUT_LANGUAGE = "simple, clear English"

# Cheapest model that does the job well.
GEMINI_MODEL = "gemini-2.5-flash"
GEMINI_LOCATION = "us-central1"

# Cap on hidden "thinking" tokens per audio analysis (billed like output). None = the
# model decides (the old behaviour, usually the larger bill). 0 = off. Compare the
# thinking tokens in `python usage_report.py` before and after; if summaries get
# worse, raise it or set None.
AUDIO_THINKING_BUDGET = 1024

# --- Cost report (python usage_report.py) ---------------------------------------
# Every Gemini call's tokens are saved in ai_usage.db. To see rupees as well, fill
# in the prices from Google's Vertex AI pricing page for the model above, per 1
# million tokens, in the currency named below. Left empty on purpose: the report
# shows tokens only until real prices are entered. "audio_input" falls back to
# "input" when not set. Thinking tokens are billed as output.
TOKEN_PRICE_CURRENCY = "INR"
TOKEN_PRICE_PER_MILLION = {
    "default": {"input": None, "audio_input": None, "output": None},
}
