import unittest

from counsellor_names import canonical_name
from sheet_safety import plan_safe_updates

L = "https://drive.google.com/file/d/{}/view"


class SafeWriteTests(unittest.TestCase):
    def test_update_goes_to_the_row_that_holds_the_recording_now(self):
        links = ["recording_link", L.format("AAA111aaaa"), L.format("BBB222bbbb")]
        files = ["file_name", "a.mp3", "b.mp3"]
        pending = [{"file_id": "BBB222bbbb", "recording_link": L.format("BBB222bbbb"),
                    "file_name": "b.mp3", "values": ["Rizu"]}]
        updates, to_append, skipped = plan_safe_updates(pending, links, files)
        self.assertEqual(updates, [{"range_row": 3, "values": ["Rizu"]}])
        self.assertEqual((to_append, skipped), ([], []))

    def test_rows_that_moved_are_followed_not_overwritten(self):
        # The row that USED to be row 2 (Amita's call) moved to row 3.
        links = ["recording_link", L.format("BBB222bbbb"), L.format("AAA111aaaa")]
        files = ["file_name", "b.mp3", "a.mp3"]
        pending = [{"file_id": "AAA111aaaa", "recording_link": L.format("AAA111aaaa"),
                    "file_name": "a.mp3", "values": ["Amita Pal"]}]
        updates, _, _ = plan_safe_updates(pending, links, files)
        self.assertEqual(updates[0]["range_row"], 3)

    def test_unknown_recording_is_appended(self):
        pending = [{"file_id": "CCC333cccc", "recording_link": L.format("CCC333cccc"),
                    "file_name": "c.mp3", "values": ["X"]}]
        updates, to_append, _ = plan_safe_updates(pending, ["recording_link"], ["file_name"])
        self.assertEqual((updates, to_append), ([], [["X"]]))

    def test_duplicate_or_mismatched_rows_are_never_written(self):
        links = ["recording_link", L.format("AAA111aaaa"), L.format("AAA111aaaa")]
        files = ["file_name", "a.mp3", "a.mp3"]
        pending = [{"file_id": "AAA111aaaa", "recording_link": L.format("AAA111aaaa"),
                    "file_name": "a.mp3", "values": ["X"]}]
        updates, to_append, skipped = plan_safe_updates(pending, links, files)
        self.assertEqual((updates, to_append, len(skipped)), ([], [], 1))

        links = ["recording_link", L.format("AAA111aaaa")]
        files = ["file_name", "someone-else.mp3"]
        updates, to_append, skipped = plan_safe_updates(pending, links, files)
        self.assertEqual((updates, to_append, len(skipped)), ([], [], 1))


class NameTests(unittest.TestCase):
    def test_variants_map_to_one_name(self):
        self.assertEqual(canonical_name("Lina"), "Lina Mondal")
        self.assertEqual(canonical_name("PREETI BARKHANE"), "Preeti Barkhane")
        self.assertEqual(canonical_name("Anukriti Kaithwas "), "Anukriti Kaithwas")
        self.assertEqual(canonical_name("avantika  tripathi"), "Avantika Tripathi")
        self.assertEqual(canonical_name("Rizu"), "Rizu")
        self.assertEqual(canonical_name("Amita Pal"), "Amita Pal")


if __name__ == "__main__":
    unittest.main()
