"""
One spelling per counsellor.

The same person was showing up as two counsellors in the Overview, e.g.
"Lina" / "Lina Mondal", "PREETI BARKHANE" / "Preeti Barkhane",
"Avantika tripathi" / "Avantika Tripathi", "Anukriti Kaithwas " (extra space).

canonical_name() fixes this in two steps:
  1. ALIASES  -- old/short names that belong to a known person (edit below).
  2. Case and extra spaces are ignored; the spelling in CANONICAL wins,
     otherwise every word is capitalised ("aastha kumari" -> "Aastha Kumari").

Every script reads counsellor names through this function, so the Master
sheet, predictions and the Overview always group the same person together.
"""

import re

# old or short name (any case)  ->  correct full name
ALIASES = {
    "lina": "Lina Mondal",
}


# Preferred spelling for names that appear in more than one case/spacing.
CANONICAL = [
    "Preeti Barkhane",
    "Avantika Tripathi",
    "Kajal Sharma",
    "Anukriti Kaithwas",
    "Vaibhavi Shukla",
]

_CANON_BY_KEY = {re.sub(r"\s+", " ", n).strip().lower(): n for n in CANONICAL}


def _key(name):
    return re.sub(r"\s+", " ", str(name or "")).strip().lower()


def canonical_name(name):
    key = _key(name)
    if not key:
        return ""
    if key in ALIASES:
        return ALIASES[key]
    if key in _CANON_BY_KEY:
        return _CANON_BY_KEY[key]
    return " ".join(w[:1].upper() + w[1:].lower() for w in key.split(" "))
