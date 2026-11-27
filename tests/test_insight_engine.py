import random
import unittest

import pandas as pd

import insight_engine as ie
import counsellor_overview as co


def make_frame(rows):
    """rows: dicts with counsellor_name, conv, plus any behaviour overrides."""
    out = []
    for i, r in enumerate(rows):
        base = {"idx": i, "counsellor_name": "A", "_call_dt": pd.Timestamp("2026-10-10"),
                "rec_link": f"https://drive.google.com/file/d/{i}/view", "call_stage": "First_Inquiry",
                "student_intent": "Medium", "conv": 0.0}
        for k in ie.BEHAVIOUR_AND_REASON_KEYS:
            base[k] = False
        base.update(r)
        out.append(base)
    return pd.DataFrame(out)


def rate_rows(name, key, n_true, n_false, conv_true, conv_false, **extra):
    """n_true calls with behaviour True, n_false with it False, given conversions."""
    rows = []
    for i in range(n_true):
        rows.append({"counsellor_name": name, key: True, "conv": 1.0 if i < conv_true else 0.0, **extra})
    for i in range(n_false):
        rows.append({"counsellor_name": name, key: False, "conv": 1.0 if i < conv_false else 0.0, **extra})
    return rows


class RuleSetTest(unittest.TestCase):
    def test_demo_is_never_a_command(self):
        # calls with a demo discussion convert LESS in our data, so it must not be advice
        self.assertNotIn("demo_or_trial_step", ie.BEHAVIOURS)

    def test_every_command_is_a_direct_instruction(self):
        banned = ("should", "try to", "consider", "could ")
        for key, b in ie.BEHAVIOURS.items():
            self.assertFalse(any(w in b["command"].lower() for w in banned), key)

    def test_behaviour_with_wrong_direction_is_switched_off(self):
        # concrete_next_step is assumed GOOD; if it converts less it must not be issued
        frame = make_frame(rate_rows("A", "concrete_next_step_agreed", 60, 60, 10, 30))
        self.assertNotIn("concrete_next_step_agreed", ie.validated_behaviours(frame))

    def test_behaviour_with_proven_effect_is_switched_on(self):
        frame = make_frame(rate_rows("A", "concrete_next_step_agreed", 80, 80, 40, 20))
        v = ie.validated_behaviours(frame)
        self.assertIn("concrete_next_step_agreed", v)
        self.assertGreater(v["concrete_next_step_agreed"]["impact"], 0)

    def test_unclear_effect_is_switched_off(self):
        frame = make_frame(rate_rows("A", "concrete_next_step_agreed", 80, 80, 30, 29))
        self.assertNotIn("concrete_next_step_agreed", ie.validated_behaviours(frame))

    def test_not_enough_calls_means_no_rule(self):
        frame = make_frame(rate_rows("A", "concrete_next_step_agreed", 20, 20, 15, 2))
        self.assertEqual(ie.validated_behaviours(frame), {})

    def test_pending_calls_do_not_count_as_results(self):
        rows = rate_rows("A", "concrete_next_step_agreed", 80, 80, 40, 20)
        frame = make_frame(rows + [{"conv": float("nan")}] * 50)
        self.assertIn("concrete_next_step_agreed", ie.validated_behaviours(frame))


class AssessTest(unittest.TestCase):
    VALID = {"concrete_next_step_agreed": {"impact": 15.0, "with": 40.0, "without": 25.0, "p": 0.0}}

    def team_with_rate(self, rate_true, n=60):
        rows = []
        for i in range(n):
            rows.append({"counsellor_name": "TEAM", "concrete_next_step_agreed": i < n * rate_true})
        return rows

    def test_counsellor_clearly_behind_gets_a_command_with_evidence(self):
        mine = [{"counsellor_name": "A", "concrete_next_step_agreed": i < 4} for i in range(20)]
        frame = make_frame(mine + self.team_with_rate(0.6))
        cmds, strengths, info = ie.assess(frame[frame["counsellor_name"] == "A"], frame, self.VALID)
        self.assertEqual(len(cmds), 1)
        self.assertIn("16 of 20 calls", cmds[0]["evidence"])
        self.assertTrue(cmds[0]["text"].startswith("Before you end any call"))
        self.assertTrue(info["enough_calls"])
        self.assertEqual(strengths, [])

    def test_counsellor_in_line_with_team_gets_nothing(self):
        mine = [{"counsellor_name": "A", "concrete_next_step_agreed": i < 12} for i in range(20)]
        frame = make_frame(mine + self.team_with_rate(0.6))
        cmds, _, _ = ie.assess(frame[frame["counsellor_name"] == "A"], frame, self.VALID)
        self.assertEqual(cmds, [])

    def test_counsellor_ahead_of_team_gets_a_strength_not_a_command(self):
        mine = [{"counsellor_name": "A", "concrete_next_step_agreed": i < 19} for i in range(20)]
        frame = make_frame(mine + self.team_with_rate(0.5))
        cmds, strengths, _ = ie.assess(frame[frame["counsellor_name"] == "A"], frame, self.VALID)
        self.assertEqual(cmds, [])
        self.assertEqual(len(strengths), 1)
        self.assertIn("Keep doing it", strengths[0]["text"])

    def test_too_few_calls_gives_no_command(self):
        mine = [{"counsellor_name": "A", "concrete_next_step_agreed": False} for _ in range(6)]
        frame = make_frame(mine + self.team_with_rate(0.9))
        cmds, _, info = ie.assess(frame[frame["counsellor_name"] == "A"], frame, self.VALID)
        self.assertEqual(cmds, [])
        self.assertFalse(info["enough_calls"])

    def test_two_slips_never_become_advice(self):
        # 2 misses in 10 calls is 20 against a team that almost never misses; still not advice
        mine = [{"counsellor_name": "A", "one_way_feature_dump": i < 2} for i in range(10)]
        team = [{"counsellor_name": "TEAM", "one_way_feature_dump": False} for _ in range(60)]
        valid = {"one_way_feature_dump": {"impact": -14.0, "with": 20.0, "without": 34.0, "p": 0.0}}
        frame = make_frame(mine + team)
        cmds, _, _ = ie.assess(frame[frame["counsellor_name"] == "A"], frame, valid)
        self.assertEqual(cmds, [])

    def test_students_who_were_not_ready_are_ignored(self):
        # the counsellor's weak calls are all with Low-intent students: not a fair comparison
        mine = [{"counsellor_name": "A", "concrete_next_step_agreed": False, "student_intent": "Low"}
                for _ in range(30)]
        frame = make_frame(mine + self.team_with_rate(0.9))
        cmds, _, info = ie.assess(frame[frame["counsellor_name"] == "A"], frame, self.VALID)
        self.assertEqual(cmds, [])
        self.assertFalse(info["enough_calls"])

    def test_discovery_only_counts_first_calls(self):
        valid = {"needs_discovery_done": {"impact": 16.0, "with": 41.0, "without": 25.0, "p": 0.0}}
        mine = [{"counsellor_name": "A", "needs_discovery_done": False, "call_stage": "Follow_Up"}
                for _ in range(30)]
        team = [{"counsellor_name": "TEAM", "needs_discovery_done": True} for _ in range(60)]
        frame = make_frame(mine + team)
        cmds, _, _ = ie.assess(frame[frame["counsellor_name"] == "A"], frame, valid)
        self.assertEqual(cmds, [])

    def test_counsellor_is_compared_on_the_same_kind_of_summary(self):
        # Calls inside the 15-day buffer read worse for EVERYONE (shorter summaries).
        # A counsellor whose calls are all buffer calls must not look behind for that reason.
        mine = [{"counsellor_name": "A", "src": "pending", "concrete_next_step_agreed": i < 8}
                for i in range(20)]                                     # 40 percent
        team = ([{"counsellor_name": "T", "src": "master", "concrete_next_step_agreed": i < 30}
                 for i in range(60)]                                    # 50 percent on master
                + [{"counsellor_name": "T", "src": "pending", "concrete_next_step_agreed": i < 12}
                   for i in range(30)])                                 # 40 percent on pending
        frame = make_frame(mine + team)
        cmds, _, _ = ie.assess(frame[frame["counsellor_name"] == "A"], frame, self.VALID)
        self.assertEqual(cmds, [])

    def test_at_most_three_commands(self):
        valid = {k: {"impact": 15.0 * ie.BEHAVIOURS[k]["sign"], "with": 40.0, "without": 25.0, "p": 0.0}
                 for k in ie.BEHAVIOURS}
        mine, team = [], []
        for i in range(30):
            m, t = {"counsellor_name": "A"}, {"counsellor_name": "TEAM"}
            for k, b in ie.BEHAVIOURS.items():
                m[k] = (b["sign"] < 0)                       # always does the wrong thing
                right = (i % 10 != 0)                        # team does the right thing 9 times in 10
                t[k] = right if b["sign"] > 0 else (not right)
            mine.append(m)
            team.append(t)
        frame = make_frame(mine + team * 2)
        cmds, _, _ = ie.assess(frame[frame["counsellor_name"] == "A"], frame, valid)
        self.assertEqual(len(cmds), 3)


class LinksAndReasonsTest(unittest.TestCase):
    def test_review_links_prefer_ready_students_and_skip_used(self):
        rows = [{"concrete_next_step_agreed": False, "student_intent": "Medium",
                 "_call_dt": pd.Timestamp("2026-10-20")},
                {"concrete_next_step_agreed": False, "student_intent": "High",
                 "_call_dt": pd.Timestamp("2026-10-01")},
                {"concrete_next_step_agreed": True, "student_intent": "High"}]
        frame = make_frame(rows)
        links = ie.review_links(frame, "concrete_next_step_agreed")
        self.assertEqual(len(links), 2)
        self.assertEqual(links[0], frame.loc[1, "rec_link"])     # High intent first
        again = ie.review_links(frame, "concrete_next_step_agreed", exclude={links[0]})
        self.assertEqual(again, [links[1]])

    def test_lost_reasons_need_enough_calls_and_share(self):
        rows = [{"conv": 0.0, "fee_concern_raised": i < 4} for i in range(10)]
        self.assertEqual(ie.lost_reason_text(make_frame(rows)), "Fee or budget (4 of 10)")
        self.assertEqual(ie.lost_reason_text(make_frame(rows[:3])), "Not enough lost calls to tell")
        rows = [{"conv": 0.0, "fee_concern_raised": i < 1} for i in range(10)]
        self.assertEqual(ie.lost_reason_text(make_frame(rows)), "No single reason stands out")

    def test_no_next_step_is_never_listed_as_a_reason(self):
        self.assertNotIn("concrete_next_step_agreed", ie.LOST_REASONS)


class SummaryTest(unittest.TestCase):
    def cmd(self, short):
        return {"short": short}

    def test_summary_only_repeats_the_commands(self):
        s = ie.summary_text(20, "Below team", "Dropping", [self.cmd("do a"), self.cmd("do b")], [], "", True)
        self.assertIn("First priority: do a.", s)
        self.assertIn("Second: do b.", s)
        self.assertIn("below the team average", s)
        self.assertIn("dropping", s)

    def test_below_team_without_a_clear_cause_is_said_plainly(self):
        s = ie.summary_text(20, "Below team", "Steady", [], [], "", True)
        self.assertIn("No single behaviour explains the gap", s)

    def test_no_recent_calls(self):
        s = ie.summary_text(0, "Too few calls to compare", "No calls this period", [], [], "", False)
        self.assertIn("No calls with a final result", s)
        s = ie.summary_text(1, "Too few calls to compare", "", [], [], "", False)
        self.assertIn("Only 1 call with", s)


class ProgressTest(unittest.TestCase):
    def frame_for(self, prev_followed, now_followed, n=20):
        rows = []
        for i in range(n):
            rows.append({"counsellor_name": "A", "_call_dt": pd.Timestamp("2026-09-20"),
                         "concrete_next_step_agreed": i < prev_followed})
            rows.append({"counsellor_name": "A", "_call_dt": pd.Timestamp("2026-10-20"),
                         "concrete_next_step_agreed": i < now_followed})
        return make_frame(rows)

    def run_progress(self, frame):
        return ie.progress_for(frame, "A", "concrete_next_step_agreed",
                               pd.Timestamp("2026-09-01"), pd.Timestamp("2026-10-01"),
                               pd.Timestamp("2026-10-01"), pd.Timestamp("2026-11-01"))

    def test_improved(self):
        p = self.run_progress(self.frame_for(6, 15))
        self.assertEqual(p["status"], "Improved")
        self.assertEqual(p["change"], 45)

    def test_slipped(self):
        self.assertEqual(self.run_progress(self.frame_for(15, 6))["status"], "Slipped")

    def test_no_clear_change(self):
        self.assertEqual(self.run_progress(self.frame_for(10, 11))["status"], "No clear change")

    def test_too_few_calls(self):
        self.assertEqual(self.run_progress(self.frame_for(3, 5, n=5))["status"], "Too few calls to tell")


class BuildTablesTest(unittest.TestCase):
    """End to end on made-up data: shapes match the sheet headers, nothing crashes."""

    def setUp(self):
        random.seed(7)
        today = pd.Timestamp("2026-10-31")
        rows = []
        n = 0
        for name, good in (("Asha Rao", 0.8), ("Bina Das", 0.15), ("Chitra Nair", 0.5)):
            for d in range(1, 90):
                for _ in range(2):
                    n += 1
                    date = today - pd.Timedelta(days=d)
                    followed = random.random() < good
                    conv = random.random() < (0.45 if followed else 0.15)
                    mature = d >= 16
                    tag = ("Converted (Yes)" if conv else "Not Converted") if mature or conv else "Pending"
                    rows.append({"counsellor_name": name, "recording_link": f"https://drive.google.com/file/d/f{n}/view",
                                 "call_date": date.strftime("%Y-%m-%d"), "conversion_tag": tag,
                                 "joining_date": date.strftime("%d %b %Y") if conv else "",
                                 "call_description": f"call {n} " + ("fixed" if followed else "vague") + " " * 40,
                                 "_followed": followed})
        self.df = pd.DataFrame(rows)
        self.today = today

    def extract(self, texts):
        out = {}
        for rid, t in texts.items():
            followed = "fixed" in str(t)
            s = {k: None for k in ie.BEHAVIOUR_AND_REASON_KEYS}
            for k in ie.BEHAVIOUR_AND_REASON_KEYS:
                s[k] = False
            s["concrete_next_step_agreed"] = followed
            s["student_intent"], s["call_stage"] = "Medium", "First_Inquiry"
            out[rid] = s
        return out

    def test_tables_have_the_right_shape(self):
        mdf = co.prepare_master(self.df.drop(columns=["_followed"]).assign(ai_status="COMPLETED"))
        mdf = mdf[mdf["_decided"]]
        pending = pd.DataFrame(columns=["counsellor_name", "recording_link", "_call_dt", "call_description",
                                        "_decided", "_conv_final", "_pre_enrolled", "conversion_tag"])
        out = co.build_tables(mdf, pending, self.extract, {"Bina Das": 3}, {}, self.today)
        for r in out["overview_rows"]:
            self.assertEqual(len(r), len(co.OVERVIEW_HEADERS))
        for r in out["progress_rows"]:
            self.assertEqual(len(r), len(co.PROGRESS_HEADERS))
        for r in out["dashboard_rows"]:
            self.assertEqual(len(r), len(co.DASHBOARD_HEADERS))
        for r in out["history_rows"]:
            self.assertEqual(len(r), len(co.HISTORY_HEADERS))
        self.assertEqual(out["progress_rows"][0][0], "TEAM (all counsellors)")

        by = {r[0]: r for r in out["overview_rows"]}
        do_next = co.OVERVIEW_HEADERS.index("Do This Next (most important first)")
        self.assertIn("fix the next step with a day and time", by["Bina Das"][do_next])
        self.assertNotIn("fix the next step", by["Asha Rao"][do_next])
        self.assertEqual(by["Bina Das"][co.OVERVIEW_HEADERS.index("Hot Leads To Call Now")], 3)
        self.assertTrue(any(r[2] == "concrete_next_step_agreed" for r in out["new_log_rows"]))

    def test_known_command_is_not_logged_twice(self):
        mdf = co.prepare_master(self.df.drop(columns=["_followed"]).assign(ai_status="COMPLETED"))
        mdf = mdf[mdf["_decided"]]
        pending = pd.DataFrame(columns=["counsellor_name", "recording_link", "_call_dt", "call_description",
                                        "_decided", "_conv_final", "_pre_enrolled", "conversion_tag"])
        given = {("Bina Das", "concrete_next_step_agreed"): "2026-10-01"}
        out = co.build_tables(mdf, pending, self.extract, {}, given, self.today)
        self.assertFalse(any(r[1] == "Bina Das" and r[2] == "concrete_next_step_agreed"
                             for r in out["new_log_rows"]))
        row = next(r for r in out["progress_rows"] if r[0] == "Bina Das")
        self.assertEqual(row[co.PROGRESS_HEADERS.index("First Given On")], "2026-10-01")


if __name__ == "__main__":
    unittest.main()
