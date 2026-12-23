import importlib.util
import os
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("guard_overseer", ROOT / "scripts" / "overseer.py")
assert SPEC is not None and SPEC.loader is not None
overseer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(overseer)


class OverseerTests(unittest.TestCase):
    def test_a_live_pid_that_is_not_the_guard_is_not_alive(self):
        self.assertFalse(overseer.pid_alive(os.getppid()))
        self.assertFalse(overseer.pid_alive(None))

    def test_secrets_never_reach_the_model(self):
        out = overseer.redact_text(
            "OPENROUTER_API_KEY=abcdef123456 Authorization: Bearer abcdefghijklmnop sk-1234567890abcdef99"
        )
        for secret in ("abcdef123456", "abcdefghijklmnop", "1234567890abcdef99"):
            self.assertNotIn(secret, out)

    def test_an_unknown_action_is_dropped_and_clear_offers_no_buttons(self):
        bad = {"verdict": "stop", "headline": "x", "choices": [{"action": "rm -rf", "label": "go"}]}
        self.assertEqual(overseer.validate(bad)["choices"], [])
        clear = {"verdict": "clear", "headline": "x", "choices": [{"action": "retry", "label": "go"}]}
        self.assertEqual(overseer.validate(clear)["choices"], [])


if __name__ == "__main__":
    unittest.main()
