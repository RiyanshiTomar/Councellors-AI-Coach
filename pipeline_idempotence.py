"""Pure helpers for idempotent recording lookup and analysis-cache reuse."""

import json
import re
from datetime import datetime
from urllib.parse import parse_qs, urlsplit


PENDING_CACHE_VERSION = "v8-facts"
NEW_UPLOAD_CUTOFF = "2026-10-05T18:29:28+05:30"


def created_after_cutoff(created_time, cutoff=NEW_UPLOAD_CUTOFF):
    """Return whether a Drive createdTime is strictly after the fixed baseline."""
    try:
        created = datetime.fromisoformat(str(created_time).replace("Z", "+00:00"))
        baseline = datetime.fromisoformat(cutoff)
    except (TypeError, ValueError):
        return False
    if created.tzinfo is None or baseline.tzinfo is None:
        return False
    return created > baseline


def _drive_file_id(recording_link):
    link = str(recording_link or "").strip()
    if not link:
        return None

    parsed = urlsplit(link)
    query_id = parse_qs(parsed.query).get("id", [])
    if query_id and query_id[0]:
        return query_id[0]

    match = re.search(r"/(?:file/)?d/([^/]+)", parsed.path, re.IGNORECASE)
    if match:
        return match.group(1)

    if not parsed.scheme and re.fullmatch(r"[A-Za-z0-9_-]{10,}", link):
        return link
    return None


def recording_identity_keys(file_id=None, recording_link=None):
    """Return stable Drive-ID and normalized-link identities for a recording."""
    keys = []
    drive_id = str(file_id or "").strip() or _drive_file_id(recording_link)
    if drive_id:
        keys.append(f"drive:{drive_id}")

    link = str(recording_link or "").strip()
    if link:
        parsed = urlsplit(link)
        if parsed.scheme and parsed.netloc:
            normalized = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"
            if parsed.query:
                normalized = f"{normalized}?{parsed.query}"
        else:
            normalized = link.rstrip("/")
        link_key = f"link:{normalized}"
        if link_key not in keys:
            keys.append(link_key)
    return tuple(keys)


def index_master_rows(rows):
    """Index each existing Master row by its Drive ID and recording link."""
    index = {}
    for row_number, row in enumerate(rows, start=2):
        recording_link = row.get("recording_link", "")
        for key in recording_identity_keys(recording_link=recording_link):
            index.setdefault(key, (row_number, row))
    return index


def find_master_row(index, file_id, recording_link):
    for key in recording_identity_keys(file_id, recording_link):
        if key in index:
            return index[key]
    return None


def completed_row_from_json(row_meta_json, width, recording_link=""):
    """Parse a saved completed row; do not infer completion from DB status alone."""
    try:
        row = json.loads(row_meta_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(row, list) or len(row) != width:
        return None
    if str(row[18]).strip().upper() not in {"COMPLETED", "DONE"}:
        return None
    if not str(row[2]).strip() and recording_link:
        row[2] = recording_link
    return [sheet_cell_value(value) for value in row]


def sheet_cell_value(value):
    """Convert nested model output into a Google Sheets-supported scalar."""
    if isinstance(value, (list, tuple)):
        items = [str(sheet_cell_value(item)).strip() for item in value if item is not None]
        return " | ".join(item for item in items if item)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    if value is None:
        return "-"
    return value


def sheet_row_values(values):
    return [sheet_cell_value(value) for value in values]


def analysis_from_pending_cache(entry):
    """Map the predictor's outcome-blind analysis to Master-compatible fields."""
    if not isinstance(entry, dict):
        return None
    required = (
        "call_description", "student_persona", "core_resistance",
        "objection_handling_score", "closing_skill_score", "overall_pitch_score",
        "why_not_convert", "what_to_say_next",
    )
    if any(key not in entry or entry[key] in (None, "") for key in required):
        return None

    next_action = entry["what_to_say_next"]
    return {
        "call_description": entry["call_description"],
        "student_persona": entry["student_persona"],
        "core_resistance": entry["core_resistance"],
        "admission_attribution": "-",
        "counsellor_winning_strike": "-",
        "the_drop_off_leakage": entry["why_not_convert"],
        "objection_handling_score": entry["objection_handling_score"],
        "closing_skill_score": entry["closing_skill_score"],
        "overall_pitch_score": entry["overall_pitch_score"],
        "next_action_playbook": next_action,
        "huddle_script": next_action,
    }


def analyze_or_reuse(is_known_recording, cached_analysis, analyzer,
                     is_after_cutoff=True, allow_known=False,
                     allow_pre_cutoff=False):
    """Call analyzer only when the caller has granted this lifecycle transition."""
    if isinstance(cached_analysis, dict) and cached_analysis:
        return cached_analysis, "reused"
    if is_known_recording and not allow_known:
        return None, "deferred"
    if not is_after_cutoff and not allow_pre_cutoff:
        return None, "deferred"
    return analyzer(), "analyzed"


def recording_analysis_action(file_status, age_days, erp_hit, master_completed,
                             is_after_cutoff, has_saved_analysis):
    """Choose the one allowed analysis/recovery action for a Drive recording."""
    if master_completed:
        return "skip_completed"
    if file_status == "COMPLETED":
        return "reuse" if has_saved_analysis else "defer"
    if file_status is None and not is_after_cutoff:
        return "defer"
    if age_days <= 15 and not erp_hit:
        return "wait_buffer"
    if has_saved_analysis:
        return "reuse"
    if file_status == "SKIPPED_RECENT":
        return "analyze"
    if file_status is None:
        return "analyze"
    return "defer"


def recording_conversion_tag(erp_hit):
    return "Converted (Yes)" if erp_hit else "Not Converted"
