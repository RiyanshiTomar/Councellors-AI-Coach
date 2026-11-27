"""
================================================================================
 FOCUS CONFIG  --  ek hi jagah jahan tumhare 5 focus counsellors ke naam hain
================================================================================
dashboard_builder.py AUR conversion_predictor.py dono yahi list use karte hain,
taaki naam do jagah likhne / mismatch hone ka risk na rahe.

>>> YAHAN APNE 5 (ya jitne bhi) FOCUS COUNSELLORS ke EXACT naam daalo <<<
Spelling bilkul Master_Call_Intelligence ke `counsellor_name` column jaisi honi
chahiye (case + spaces same). Verify karne ke liye:
    python -c "import sqlite3;print([r[0] for r in sqlite3.connect('pipeline_state.db').execute('SELECT DISTINCT counsellor_name FROM file_status ORDER BY 1')])"
"""

FOCUS_COUNSELLORS = [
    "Sonali Sahoo",
    "Ayushi Nigam",
    "Karishma Jangid",
    "Palak Rambhad",
    "Shivanshi Awasthi",
]
