import unittest

import conversion_predictor as cp
import counsellor_overview as co


class SheetLayoutTest(unittest.TestCase):
    def test_prediction_row_matches_headers(self):
        c = {"counsellor_name": "Rizu", "file_name": "9876543210.mp3",
             "rec_link": "https://drive.google.com/file/d/abc/view",
             "call_date_str": "2026-10-01", "resistance_raw": "Fees"}
        row = cp.prediction_sheet_row(c, {"why_not_convert": "x", "what_to_say_next": "y"},
                                      5, "High", "Call today.")
        self.assertEqual(len(row) + 1, len(cp.PREDICTIONS_HEADERS))  # + Remarks
        self.assertEqual(cp.PREDICTIONS_HEADERS[-1], "Remarks")
        self.assertEqual(row[0], "Rizu")
        self.assertEqual(row[cp.PREDICTIONS_HEADERS.index("Follow-Up Priority")], "High")

    def test_prediction_row_short_objection_and_unknown_date(self):
        c = {"counsellor_name": "Rizu", "file_name": "9876543210.mp3",
             "rec_link": "https://drive.google.com/file/d/abc/view",
             "call_date_str": "-", "resistance_raw": "A long AI sentence about fees"}
        row = cp.prediction_sheet_row(c, {}, 14, "Low", "x", objection_label="Price / Discount Concern")
        h = cp.PREDICTIONS_HEADERS
        self.assertEqual(row[h.index("Days Left To Convert")], "")
        self.assertEqual(row[h.index("Main Objection")], "Price / Discount Concern")
        row = cp.prediction_sheet_row(c, {}, 14, "Low", "x", objection_label="Uncategorized")
        self.assertEqual(row[h.index("Main Objection")], "A long AI sentence about fees")

    def test_test_predictions_headers_are_model_columns(self):
        self.assertIn("correct_prediction", cp.TEST_PREDICTIONS_HEADERS)

    def test_overview_columns_are_short(self):
        self.assertLessEqual(len(co.OVERVIEW_HEADERS), 15)
        self.assertEqual(co.OVERVIEW_HEADERS[0], "Counsellor")
        self.assertEqual(co.OVERVIEW_HEADERS[-1], "Remarks")

    def test_trend_table(self):
        import pandas as pd
        df = pd.DataFrame({
            "counsellor_name": ["Rizu"] * 12 + ["Amita Pal"] * 2,
            "_call_dt": pd.to_datetime(["2026-08-25"] * 6 + ["2026-08-01"] * 6
                                       + ["2026-08-25"] * 2),
            "_decided": [True] * 14, "_pre_enrolled": [False] * 14,
            "_conv_final": [1, 1, 1, 0, 0, 0] + [1, 0, 0, 0, 0, 0] + [1, 0],
        })
        headers, rows = co.build_trend_table(df, today="2026-10-06")
        self.assertEqual(rows[0][0], "TEAM (all counsellors)")
        for r in rows:
            self.assertEqual(len(r), len(headers))
        rizu = next(r for r in rows if r[0] == "Rizu")
        self.assertEqual(rizu[-2], 50.0)      # latest period: 3 of 6
        self.assertEqual(rizu[-3], 16.7)      # previous period: 1 of 6
        amita = next(r for r in rows if r[0] == "Amita Pal")
        self.assertEqual(amita[-2], "")       # 2 calls: too few, left blank

if __name__ == "__main__":
    unittest.main()
