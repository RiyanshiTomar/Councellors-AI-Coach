import os
import sqlite3
import tempfile
import types
import unittest

import usage_log
import usage_report


def fake_response(prompt=1000, out=200, thinking=300, audio=900):
    meta = types.SimpleNamespace(
        prompt_token_count=prompt, candidates_token_count=out, thoughts_token_count=thinking,
        total_token_count=prompt + out + thinking,
        prompt_tokens_details=[types.SimpleNamespace(modality="AUDIO", token_count=audio),
                               types.SimpleNamespace(modality="TEXT", token_count=prompt - audio)])
    return types.SimpleNamespace(text="{}", usage_metadata=meta)


class FakeClient:
    def __init__(self, response=None, fail=False):
        self.calls = 0

        def generate_content(**kwargs):
            self.calls += 1
            if fail:
                raise RuntimeError("boom")
            return response

        self.models = types.SimpleNamespace(generate_content=generate_content)


class UsageLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = usage_log.USAGE_DB_PATH
        usage_log.USAGE_DB_PATH = os.path.join(self.tmp, "ai_usage.db")
        usage_log.clear_context()

    def tearDown(self):
        usage_log.USAGE_DB_PATH = self.old

    def rows(self):
        conn = sqlite3.connect(usage_log.USAGE_DB_PATH)
        try:
            return conn.execute("SELECT task, counsellor, call_ref, prompt_tokens, audio_tokens, "
                                "output_tokens, thinking_tokens FROM ai_usage ORDER BY id").fetchall()
        finally:
            conn.close()

    def test_audio_call_is_recorded_with_counsellor_and_all_token_kinds(self):
        client = usage_log.instrument(FakeClient(fake_response()), "intelligence_engine")
        usage_log.set_context("Rizu", "9876543210.mp3")
        audio_part = types.SimpleNamespace(inline_data=b"x", file_data=None)
        client.models.generate_content(model="m", contents=[audio_part, "prompt"])
        self.assertEqual(self.rows(), [("audio_call_analysis", "Rizu", "9876543210.mp3", 1000, 900, 200, 300)])

    def test_text_call_is_not_tied_to_the_last_recording(self):
        client = usage_log.instrument(FakeClient(fake_response(audio=0)), "call_signals")
        usage_log.set_context("Rizu", "9876543210.mp3")
        client.models.generate_content(model="m", contents=["just text"])
        task, counsellor, call_ref = self.rows()[0][:3]
        self.assertEqual((task, counsellor, call_ref), ("text:call_signals", "", ""))

    def test_failed_call_still_fails_and_logs_nothing(self):
        client = usage_log.instrument(FakeClient(fail=True), "x")
        with self.assertRaises(RuntimeError):
            client.models.generate_content(model="m", contents=["t"])
        self.assertEqual(self.rows() if os.path.exists(usage_log.USAGE_DB_PATH) else [], [])

    def test_logging_problem_never_breaks_the_call(self):
        usage_log.USAGE_DB_PATH = os.path.join(self.tmp, "no_such_dir", "x.db")
        client = usage_log.instrument(FakeClient(fake_response()), "x")
        self.assertIsNotNone(client.models.generate_content(model="m", contents=["t"]))

    def test_wrapping_twice_records_once(self):
        client = FakeClient(fake_response())
        usage_log.instrument(client, "x")
        usage_log.instrument(client, "x")
        client.models.generate_content(model="m", contents=["t"])
        self.assertEqual(len(self.rows()), 1)

    def test_cost_needs_real_prices(self):
        old = usage_report.cfg.TOKEN_PRICE_PER_MILLION
        try:
            usage_report.cfg.TOKEN_PRICE_PER_MILLION = {"default": {"input": None, "output": None}}
            self.assertIsNone(usage_report.cost_of("m", 1000, 900, 200, 300))
            usage_report.cfg.TOKEN_PRICE_PER_MILLION = {"default": {"input": 10.0, "audio_input": 20.0, "output": 100.0}}
            # text in 100 * 10 + audio 900 * 20 + (200 + 300) * 100 = 69,000 per million
            self.assertAlmostEqual(usage_report.cost_of("m", 1000, 900, 200, 300), 0.069)
        finally:
            usage_report.cfg.TOKEN_PRICE_PER_MILLION = old


if __name__ == "__main__":
    unittest.main()
