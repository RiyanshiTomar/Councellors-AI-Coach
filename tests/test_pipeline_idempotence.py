import json
import unittest
from unittest.mock import Mock

from pipeline_idempotence import (
    NEW_UPLOAD_CUTOFF,
    analyze_or_reuse,
    analysis_from_pending_cache,
    completed_row_from_json,
    created_after_cutoff,
    find_master_row,
    index_master_rows,
    recording_identity_keys,
    recording_analysis_action,
    recording_conversion_tag,
    sheet_cell_value,
    sheet_row_values,
)


class RecordingIdentityTests(unittest.TestCase):
    def test_drive_id_links_match_even_when_url_forms_differ(self):
        master_link = "https://drive.google.com/file/d/Abc_123-xyz/view?usp=sharing"
        drive_link = "https://drive.google.com/open?id=Abc_123-xyz"
        index = index_master_rows([{"recording_link": master_link, "ai_status": "COMPLETED"}])

        match = find_master_row(index, "Abc_123-xyz", drive_link)

        self.assertIsNotNone(match)
        self.assertEqual(match[0], 2)

    def test_raw_link_match_is_normalized(self):
        index = index_master_rows([{"recording_link": "  https://example.test/call/  "}])

        self.assertIsNotNone(
            find_master_row(index, "different-drive-id", "https://example.test/call")
        )

    def test_identity_includes_drive_id_and_link(self):
        keys = recording_identity_keys("Abc_123-xyz", "https://example.test/call")

        self.assertEqual(keys, ("drive:Abc_123-xyz", "link:https://example.test/call"))


class RecoveryTests(unittest.TestCase):
    def test_mature_pending_without_erp_is_analyzed_once(self):
        analyzer = Mock(return_value={"call_description": "matured call"})
        action = recording_analysis_action(
            file_status="SKIPPED_RECENT",
            age_days=16,
            erp_hit=False,
            master_completed=False,
            is_after_cutoff=False,
            has_saved_analysis=False,
        )
        self.assertEqual(action, "analyze")
        result, source = analyze_or_reuse(
            is_known_recording=True,
            cached_analysis=None,
            analyzer=analyzer,
            is_after_cutoff=False,
            allow_known=True,
            allow_pre_cutoff=True,
        )
        self.assertEqual(source, "analyzed")
        self.assertEqual(result["call_description"], "matured call")
        analyzer.assert_called_once_with()
        self.assertEqual(recording_conversion_tag(False), "Not Converted")

    def test_pending_inside_buffer_waits_without_analysis(self):
        analyzer = Mock(side_effect=AssertionError("buffer calls must wait"))
        action = recording_analysis_action(
            file_status="SKIPPED_RECENT",
            age_days=15,
            erp_hit=False,
            master_completed=False,
            is_after_cutoff=False,
            has_saved_analysis=False,
        )
        self.assertEqual(action, "wait_buffer")
        analyzer.assert_not_called()

    def test_new_prebaseline_call_inside_buffer_is_not_enrolled(self):
        action = recording_analysis_action(
            file_status=None,
            age_days=7,
            erp_hit=False,
            master_completed=False,
            is_after_cutoff=False,
            has_saved_analysis=False,
        )
        self.assertEqual(action, "defer")

    def test_mature_erp_hit_is_included_as_converted(self):
        action = recording_analysis_action(
            file_status="SKIPPED_RECENT",
            age_days=16,
            erp_hit=True,
            master_completed=False,
            is_after_cutoff=False,
            has_saved_analysis=False,
        )
        self.assertEqual(action, "analyze")
        self.assertEqual(recording_conversion_tag(True), "Converted (Yes)")

    def test_completed_master_recording_is_skipped(self):
        action = recording_analysis_action(
            file_status="COMPLETED",
            age_days=30,
            erp_hit=False,
            master_completed=True,
            is_after_cutoff=False,
            has_saved_analysis=True,
        )
        self.assertEqual(action, "skip_completed")

    def test_completed_state_with_saved_analysis_is_reused(self):
        cached = {"call_description": "saved completed analysis"}
        action = recording_analysis_action(
            file_status="COMPLETED",
            age_days=30,
            erp_hit=False,
            master_completed=False,
            is_after_cutoff=False,
            has_saved_analysis=True,
        )
        analyzer = Mock(side_effect=AssertionError("saved analysis must be reused"))
        result, source = analyze_or_reuse(
            is_known_recording=True, cached_analysis=cached, analyzer=analyzer
        )
        self.assertEqual(action, "reuse")
        self.assertEqual(source, "reused")
        self.assertIs(result, cached)
        analyzer.assert_not_called()

    def test_mature_known_recording_without_cache_is_deferred_without_analyzer(self):
        analyzer = Mock(side_effect=AssertionError("must not analyze a known recording"))

        result, source = analyze_or_reuse(
            is_known_recording=True,
            cached_analysis=None,
            analyzer=analyzer,
        )

        self.assertIsNone(result)
        self.assertEqual(source, "deferred")
        analyzer.assert_not_called()

    def test_new_recording_without_cache_is_analyzed_once(self):
        analyzer = Mock(return_value={"call_description": "new call"})

        result, source = analyze_or_reuse(
            is_known_recording=False,
            cached_analysis=None,
            analyzer=analyzer,
        )

        self.assertEqual(result, {"call_description": "new call"})
        self.assertEqual(source, "analyzed")
        analyzer.assert_called_once_with()

    def test_prebaseline_untracked_recording_is_deferred(self):
        analyzer = Mock(side_effect=AssertionError("historical file must not be analyzed"))

        result, source = analyze_or_reuse(
            is_known_recording=False,
            cached_analysis=None,
            analyzer=analyzer,
            is_after_cutoff=False,
        )

        self.assertIsNone(result)
        self.assertEqual(source, "deferred")
        analyzer.assert_not_called()

    def test_upload_cutoff_is_fixed_and_timezone_aware(self):
        self.assertFalse(created_after_cutoff("2026-10-05T18:29:28+05:30"))
        self.assertFalse(created_after_cutoff("2026-10-05T12:59:28Z"))
        self.assertTrue(created_after_cutoff("2026-10-05T18:29:29+05:30"))
        self.assertFalse(created_after_cutoff("not-a-date"))
        self.assertEqual(NEW_UPLOAD_CUTOFF, "2026-10-05T18:29:28+05:30")

    def test_known_recording_with_cache_reuses_without_analyzer(self):
        analyzer = Mock(side_effect=AssertionError("cached analysis must be reused"))
        cached = {"call_description": "saved"}

        result, source = analyze_or_reuse(True, cached, analyzer)

        self.assertIs(result, cached)
        self.assertEqual(source, "reused")
        analyzer.assert_not_called()

    def test_completed_row_is_restored_and_filled_with_link(self):
        row = ["counsellor", "call.m4a", "", "2026-09-20"] + ["-"] * 14 + [
            "COMPLETED", ["summary", "follow-up"]
        ]

        restored = completed_row_from_json(json.dumps(row), 20, "https://drive.google.com/open?id=x")

        self.assertEqual(restored[2], "https://drive.google.com/open?id=x")
        self.assertEqual(restored[18], "COMPLETED")
        self.assertEqual(restored[19], "summary | follow-up")

    def test_sheet_row_values_convert_nested_ai_fields_to_scalars(self):
        row = ["counsellor", ["next step", "book demo"], {"reason": "timing"}, None]

        safe = sheet_row_values(row)

        self.assertEqual(safe, [
            "counsellor", "next step | book demo", '{"reason": "timing"}', "-"
        ])
        self.assertTrue(all(
            isinstance(value, (str, int, float, bool)) for value in safe
        ))

    def test_sheet_cell_value_handles_nested_lists_and_dicts(self):
        self.assertEqual(sheet_cell_value(["a", {"b": 1}]), 'a | {"b": 1}')

    def test_database_status_alone_does_not_validate_saved_row(self):
        self.assertIsNone(completed_row_from_json("[]", 20, "https://drive.google.com/open?id=x"))
        row = ["counsellor", "call.m4a", "link"] + ["-"] * 15 + ["PROCESSING", "summary"]

        self.assertIsNone(completed_row_from_json(json.dumps(row), 20))

    def test_pending_analysis_maps_to_master_fields_without_missing_fields(self):
        entry = {
            "call_description": "The student asked about the program.",
            "student_persona": "Student",
            "core_resistance": "Fees",
            "objection_handling_score": 7,
            "closing_skill_score": 6,
            "overall_pitch_score": 6.5,
            "why_not_convert": "Needs time",
            "what_to_say_next": "Follow up next week",
        }

        mapped = analysis_from_pending_cache(entry)

        self.assertEqual(mapped["the_drop_off_leakage"], "Needs time")
        self.assertEqual(mapped["next_action_playbook"], "Follow up next week")
        self.assertEqual(mapped["call_description"], entry["call_description"])
        self.assertIsNone(analysis_from_pending_cache({"call_description": "partial"}))


if __name__ == "__main__":
    unittest.main()
