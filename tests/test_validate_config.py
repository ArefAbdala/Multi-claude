"""Tests for the automation.json check (automation_engine._validate).

A bad automation.json should show up as an error in the Automations tab and never
get scheduled, rather than fail at run time.

Run from the repo root:  python -m unittest discover tests
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import automation_engine as ae  # noqa: E402


class ValidateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def cfg(self, **overrides) -> dict:
        """A valid headless config whose cwd "." resolves to a real temp folder."""
        cfg = dict(ae.DEFAULTS, prompt="do the thing", _base=self.base)
        cfg.update(overrides)
        return cfg

    def errors(self, **overrides) -> list[str]:
        return ae._validate(self.cfg(**overrides))

    def test_valid_config_has_no_errors(self):
        self.assertEqual(self.errors(), [])

    # ── timeout_minutes ──────────────────────────────────────────────────────

    def test_timeout_accepts_positive_numbers(self):
        for v in (30, 1, 0.5, 120.0):
            with self.subTest(value=v):
                self.assertEqual(self.errors(timeout_minutes=v), [])

    def test_timeout_rejects_booleans(self):
        # bool is a subclass of int in Python, so True used to pass as 1 minute.
        for v in (True, False):
            with self.subTest(value=v):
                self.assertIn("timeout_minutes must be a positive number",
                              self.errors(timeout_minutes=v))

    def test_timeout_rejects_zero_negative_and_non_numbers(self):
        for v in (0, -1, -0.5, "30", None, [30], {"minutes": 30}):
            with self.subTest(value=v):
                self.assertIn("timeout_minutes must be a positive number",
                              self.errors(timeout_minutes=v))

    def test_timeout_rejects_nan_and_infinity(self):
        # json.loads accepts NaN and Infinity, and neither works as a timer length.
        for v in (float("nan"), float("inf")):
            with self.subTest(value=v):
                self.assertIn("timeout_minutes must be a positive number",
                              self.errors(timeout_minutes=v))

    # ── schedule: every_minutes ──────────────────────────────────────────────

    def test_every_minutes_accepts_whole_numbers(self):
        for v in (1, 15, 1440):
            with self.subTest(value=v):
                self.assertEqual(self.errors(schedule={"every_minutes": v}), [])

    def test_every_minutes_rejects_bad_values(self):
        for v in (True, False, 0, -5, 1.5, "15", None):
            with self.subTest(value=v):
                self.assertIn("schedule.every_minutes must be an integer >= 1",
                              self.errors(schedule={"every_minutes": v}))

    # ── schedule: daily_at and days ──────────────────────────────────────────

    def test_daily_at_accepts_24h_times(self):
        for v in ("00:00", "07:23", "12:30", "23:59"):
            with self.subTest(value=v):
                self.assertEqual(self.errors(schedule={"daily_at": v}), [])

    def test_daily_at_rejects_bad_times(self):
        for v in ("24:00", "7:23", "07:60", "0723", "07:23:00", "7am", "", 723, None):
            with self.subTest(value=v):
                self.assertIn("schedule.daily_at must be HH:MM (24h)",
                              self.errors(schedule={"daily_at": v}))

    def test_days_accepts_known_day_names(self):
        for v in (None, ["mon"], ["mon", "tue", "wed", "thu", "fri"], list(ae.DAYS)):
            with self.subTest(value=v):
                self.assertEqual(self.errors(schedule={"daily_at": "09:00", "days": v}), [])

    def test_days_rejects_unknown_names_and_non_lists(self):
        msg = f"schedule.days must be a list drawn from {ae.DAYS}"
        for v in (["monday"], ["Mon"], ["mon", "funday"], "mon", {"mon": True}, 1):
            with self.subTest(value=v):
                self.assertIn(msg, self.errors(schedule={"daily_at": "09:00", "days": v}))

    # ── schedule shape ───────────────────────────────────────────────────────

    def test_schedule_null_means_on_demand(self):
        self.assertEqual(self.errors(schedule=None), [])

    def test_schedule_must_be_an_object(self):
        for v in ("daily", ["09:00"], 60):
            with self.subTest(value=v):
                self.assertIn("schedule must be null or an object", self.errors(schedule=v))

    def test_schedule_needs_a_kind(self):
        self.assertIn("schedule needs every_minutes or daily_at",
                      self.errors(schedule={"days": ["mon"]}))

    # ── the other fields ─────────────────────────────────────────────────────

    def test_empty_prompt_is_rejected(self):
        self.assertIn("prompt is empty (write it in prompt.md)", self.errors(prompt="  \n"))

    def test_unknown_permission_mode_is_rejected(self):
        self.assertTrue(self.errors(permission_mode="yolo"))

    def test_target_must_be_headless_or_a_named_panel(self):
        self.assertEqual(self.errors(target={"panel": "main"}), [])
        for v in ("panel", {"panel": ""}, {"panel": 3}, None):
            with self.subTest(value=v):
                self.assertIn('target must be "headless" or {"panel": "<panel name>"}',
                              self.errors(target=v))

    def test_missing_cwd_is_rejected_for_headless_runs(self):
        self.assertIn("cwd does not exist: no-such-folder", self.errors(cwd="no-such-folder"))


class ReadConfigTests(unittest.TestCase):
    """End to end: a bad automation.json on disk is flagged and never scheduled."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "multi-claude"
        (self.root / "automations").mkdir(parents=True)
        for name, value in {"ROOT": self.root, "AUTOMATIONS_DIR": self.root / "automations"}.items():
            patcher = mock.patch.object(ae, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, slug: str, raw_json: str) -> None:
        folder = self.root / "automations" / slug
        folder.mkdir()
        (folder / "automation.json").write_text(raw_json, encoding="utf-8")
        (folder / "prompt.md").write_text("probe\n", encoding="utf-8")

    def config_text(self, **overrides) -> str:
        cfg = {"name": "probe", "enabled": True, "cwd": ".", "permission_mode": "dontAsk",
               "schedule": {"daily_at": "07:23", "days": ["mon"]}, "target": "headless",
               "timeout_minutes": 30}
        cfg.update(overrides)
        return json.dumps(cfg)

    def test_good_file_is_scheduled(self):
        self.write("good", self.config_text())
        cfg = ae.read_config("good")
        self.assertEqual(cfg["errors"], [])
        self.assertIsNotNone(ae.next_run_time(cfg, {}))

    def test_boolean_timeout_in_file_is_flagged_and_not_scheduled(self):
        self.write("bool-timeout", self.config_text(timeout_minutes=True))
        cfg = ae.read_config("bool-timeout")
        self.assertIn("timeout_minutes must be a positive number", cfg["errors"])
        self.assertIsNone(ae.next_run_time(cfg, {}))

    def test_nan_timeout_in_file_is_flagged(self):
        self.write("nan-timeout", self.config_text().replace('"timeout_minutes": 30',
                                                             '"timeout_minutes": NaN'))
        self.assertIn("timeout_minutes must be a positive number",
                      ae.read_config("nan-timeout")["errors"])

    def test_bad_daily_time_in_file_is_flagged_and_not_scheduled(self):
        self.write("bad-time", self.config_text(schedule={"daily_at": "25:00"}))
        cfg = ae.read_config("bad-time")
        self.assertIn("schedule.daily_at must be HH:MM (24h)", cfg["errors"])
        self.assertIsNone(ae.next_run_time(cfg, {}))

    def test_invalid_json_is_reported(self):
        self.write("broken", '{"name": "broken",')
        errs = ae.read_config("broken")["errors"]
        self.assertTrue(any(e.startswith("automation.json:") for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
