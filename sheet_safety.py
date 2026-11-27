"""
Safe writes to Master_Call_Intelligence.

Why this exists (bug found on 2026-10-06):
Master rows used to be updated by a row number read at the START of a run.
A run takes hours. If any row moved in the meantime (a crash half-way through
a write, a manual sort, a deleted row, or a second run), the update landed on
a DIFFERENT call's row, so one counsellor's data showed up under another.

Rules enforced here:
  1. Never trust an old row number. Re-read the identity columns
     (counsellor_name, file_name, recording_link) just before writing, find
     the row by its recording link, and only write if that row still holds
     the same recording.
  2. New rows are always INSERTED after the last row (INSERT_ROWS). Without
     this, Google Sheets can overwrite rows that sit after a blank line.
"""

from pipeline_idempotence import recording_identity_keys

# Master column positions (1-based) of the identity columns.
COL_COUNSELLOR = 1   # A
COL_FILE_NAME = 2    # B
COL_RECORDING = 3    # C


def append_rows_safe(worksheet, rows):
    """Append rows at the very end of the sheet; never overwrite existing rows."""
    if not rows:
        return
    worksheet.append_rows(
        rows,
        value_input_option="RAW",
        insert_data_option="INSERT_ROWS",
        table_range="A1",
    )


def build_live_index(link_column_values):
    """{identity_key: row_number} from the CURRENT recording_link column.

    link_column_values is the full column C as returned by col_values(3),
    including the header in position 0. A link that appears on two rows is
    marked ambiguous (None) so we never guess which one to overwrite."""
    index = {}
    for i, link in enumerate(link_column_values[1:], start=2):
        for key in recording_identity_keys(recording_link=link):
            index[key] = None if key in index else i
    return index


def plan_safe_updates(pending, link_column_values, file_name_column_values):
    """Decide where each pending full-row update may be written.

    pending: list of dicts {"file_id", "recording_link", "file_name", "values"}
    Returns (updates, to_append, skipped):
      updates   -- [{"range_row": n, "values": [...]}] rows verified right now
      to_append -- rows whose recording is not in Master at all
      skipped   -- [(file_name, reason)] rows we refused to write
    """
    index = build_live_index(link_column_values)
    updates, to_append, skipped = [], [], []
    for item in pending:
        keys = recording_identity_keys(item.get("file_id"), item.get("recording_link"))
        rows = {index.get(k, "missing") for k in keys}
        rows.discard("missing")
        if not rows:
            to_append.append(item["values"])
            continue
        if None in rows or len(rows) > 1:
            skipped.append((item.get("file_name"), "recording appears on more than one Master row"))
            continue
        row = rows.pop()
        live_name = (file_name_column_values[row - 1]
                     if row - 1 < len(file_name_column_values) else "")
        if str(live_name).strip() != str(item.get("file_name", "")).strip():
            skipped.append((item.get("file_name"),
                            f"row {row} now holds '{live_name}', not this recording"))
            continue
        updates.append({"range_row": row, "values": item["values"]})
    return updates, to_append, skipped


def write_master_rows_safely(worksheet, pending, last_col, log):
    """Flush full-row updates + appends to Master without row-number drift."""
    if not pending:
        return
    links = worksheet.col_values(COL_RECORDING)
    files = worksheet.col_values(COL_FILE_NAME)
    updates, to_append, skipped = plan_safe_updates(pending, links, files)
    if updates:
        worksheet.batch_update([
            {"range": f"A{u['range_row']}:{last_col}{u['range_row']}", "values": [u["values"]]}
            for u in updates
        ])
    append_rows_safe(worksheet, to_append)
    for file_name, reason in skipped:
        log.warning(f"Safe-write: NOT writing {file_name}: {reason}. "
                    "Left for the next run / manual check.")
