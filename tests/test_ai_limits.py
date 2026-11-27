import time
import types
import unittest

import ai_limits
import project_config


class DeadlineTest(unittest.TestCase):
    def test_stuck_call_is_given_up(self):
        start = time.time()
        with self.assertRaises(ai_limits.AICallTimeout):
            ai_limits.call_with_deadline(lambda: time.sleep(5), seconds=0.5)
        self.assertLess(time.time() - start, 2)

    def test_result_and_errors_pass_through(self):
        self.assertEqual(ai_limits.call_with_deadline(lambda: 42, seconds=2), 42)
        with self.assertRaises(ZeroDivisionError):
            ai_limits.call_with_deadline(lambda: 1 / 0, seconds=2)


class ThinkingCapTest(unittest.TestCase):
    fake_types = types.SimpleNamespace(ThinkingConfig=lambda thinking_budget: ("cap", thinking_budget))

    def setUp(self):
        self.old = project_config.AUDIO_THINKING_BUDGET

    def tearDown(self):
        project_config.AUDIO_THINKING_BUDGET = self.old

    def test_cap_is_applied(self):
        project_config.AUDIO_THINKING_BUDGET = 1024
        self.assertEqual(ai_limits.audio_thinking_config(self.fake_types), ("cap", 1024))

    def test_zero_means_off_not_unset(self):
        project_config.AUDIO_THINKING_BUDGET = 0
        self.assertEqual(ai_limits.audio_thinking_config(self.fake_types), ("cap", 0))

    def test_none_keeps_the_model_default(self):
        project_config.AUDIO_THINKING_BUDGET = None
        self.assertIsNone(ai_limits.audio_thinking_config(self.fake_types))


if __name__ == "__main__":
    unittest.main()
