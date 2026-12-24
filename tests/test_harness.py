import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("guard_harness", ROOT / "scripts" / "harness.py")
harness = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(harness)


class ParserTests(unittest.TestCase):
    def test_ignores_schema_placeholder_and_tool_json(self):
        raw = (
            '{"status":"clear","headline":"ok","actions":["verify"],"notes":[]}\n'
            'some tool output {"status":"ok","headline":"not a verdict"}\n'
            '{"status":"clear|watching|fixed|blocked","headline":"<one line>","actions":[],"notes":[]}\n'
        )
        obj = harness.extract_last_json(raw, ("clear", "watching", "fixed", "blocked"))
        self.assertEqual(obj["status"], "clear")
        self.assertEqual(obj["headline"], "ok")

    def test_ignores_non_verdict_status_when_allowed_set_is_given(self):
        raw = (
            '{"status":"clear","headline":"real verdict"}\n'
            '{"status":"ok","headline":"ask job body"}\n'
        )
        obj = harness.extract_last_json(raw, ("clear", "watching", "fixed", "blocked"))
        self.assertEqual(obj["headline"], "real verdict")

    def test_missing_verdict_raises(self):
        with self.assertRaises(ValueError):
            harness.extract_last_json("just prose, no json object", ("clear", "blocked"))

    def test_validate_handles_null_fields(self):
        result = harness.validate("guard", {"status": "clear", "headline": None, "actions": None, "notes": None})
        self.assertEqual(result["status"], "clear")
        self.assertEqual(result["headline"], "no headline")
        self.assertEqual(result["actions"], [])
        self.assertEqual(result["notes"], [])


class RedactionTests(unittest.TestCase):
    def test_masks_tokens_and_authorization_headers(self):
        raw = (
            "OPENROUTER_API_KEY=sk-or-abcdefghijklmnop\n"
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz\n"
            "token=super-secret-value\n"
            "sk-1234567890abcdef123456\n"
        )
        out = harness.redact_text(raw)
        self.assertNotIn("sk-or-abcdefghijklmnop", out)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", out)
        self.assertNotIn("super-secret-value", out)
        self.assertNotIn("1234567890abcdef123456", out)
        self.assertIn("[REDACTED]", out)

    def test_leaves_ordinary_text_alone(self):
        text = "Tctl 54.2 C, verify PASS, run 20261219-184706"
        self.assertEqual(harness.redact_text(text), text)


class LogFallbackTests(unittest.TestCase):
    def test_log_tail_falls_back_to_newest_guard_history_log(self):
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            backups = home / "backups"
            hist = backups / "guard-history"
            hist.mkdir(parents=True)
            old = hist / "20261219-184706.log"
            new = hist / "20261224-001305.log"
            old.write_text("old line\n")
            new.write_text("new line\n")
            os.utime(old, (1_000_000, 1_000_000))
            os.utime(new, (2_000_000, 2_000_000))
            run = backups / "guard-run.json"
            run.write_text(json.dumps({"log_path": str(backups / "guard-update.log")}))
            with mock.patch.object(harness, "hermes_home", return_value=home), \
                    mock.patch.object(harness, "run_file", return_value=run):
                self.assertIn("new line", harness.log_tail())


class ThermalAndScopeTests(unittest.TestCase):
    def test_thermal_blocks_at_threshold_and_honours_override(self):
        with mock.patch.object(harness, "read_tctl_c", return_value=70.0):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("OMARCHY_GUARD_IGNORE_THERMAL", None)
                self.assertEqual(harness.thermal_block(), 70.0)
            with mock.patch.dict(os.environ, {"OMARCHY_GUARD_IGNORE_THERMAL": "1"}):
                self.assertIsNone(harness.thermal_block())
        with mock.patch.object(harness, "read_tctl_c", return_value=55.0):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("OMARCHY_GUARD_IGNORE_THERMAL", None)
                self.assertIsNone(harness.thermal_block())

    def test_thermal_limit_env_override(self):
        with mock.patch.dict(os.environ, {"OMARCHY_GUARD_THERMAL_BLOCK_C": "80"}):
            self.assertEqual(harness.thermal_limit_c(), 80.0)
        with mock.patch.dict(os.environ, {"OMARCHY_GUARD_THERMAL_BLOCK_C": "nonsense"}):
            self.assertEqual(harness.thermal_limit_c(), 70.0)

    def test_one_cool_dip_is_not_cool_and_a_hot_host_is_refused(self):
        with mock.patch.object(harness.time, "sleep"), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OMARCHY_GUARD_IGNORE_THERMAL", None)
            reads = iter([80.0, 60.0, 80.0, 60.0, 60.0, 60.0])
            with mock.patch.object(harness, "read_tctl_c", side_effect=lambda: next(reads)):
                self.assertIsNone(harness.wait_until_cool(60))
            with mock.patch.object(harness, "read_tctl_c", return_value=88.0):
                self.assertEqual(harness.wait_until_cool(0), 88.0)

    def test_scope_uses_the_measured_quota_and_short_period(self):
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(harness.shutil, "which", return_value="/usr/bin/systemd-run"):
            for key in ("OMARCHY_GUARD_NO_CPU_SCOPE", "OMARCHY_GUARD_CPU_QUOTA"):
                os.environ.pop(key, None)
            cmd = harness.scoped_command(["opencode"], "u1")
        self.assertIn("CPUQuota=75%", cmd)
        self.assertIn("CPUQuotaPeriodSec=10ms", cmd)
        self.assertIn("--unit=u1", cmd)

    def test_timeout_kills_the_whole_tree(self):
        marker = f"987{os.getpid()}"
        rc, out = harness.run_captured(["sh", "-c", f"echo hi; sleep {marker} & sleep {marker}"], 1)
        self.assertEqual(rc, -1)
        self.assertIn("timed out after 1s", out)
        left = harness.run_cmd(["pgrep", "-f", f"^sleep {marker}"])[1]
        self.assertEqual(left, "")

    def test_scoped_command_can_be_disabled(self):
        base = ["opencode", "run"]
        with mock.patch.dict(os.environ, {"OMARCHY_GUARD_NO_CPU_SCOPE": "1"}):
            self.assertEqual(harness.scoped_command(base), base)


if __name__ == "__main__":
    unittest.main()
