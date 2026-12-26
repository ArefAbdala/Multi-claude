"""Tests for run_automation.py, the standalone runner Windows Task Scheduler calls."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import run_automation as ra  # noqa: E402


class SlugDirTests(unittest.TestCase):
    """A slug must never point outside the automations folder."""

    def test_bad_slugs_are_refused(self):
        for slug in ("../x", "..", "a/../../b", "x\\..\\y", "/etc", "C:/x", "UPPER", "-lead", "",
                     "ok--../x", "ok--", "ok--UP"):
            with self.subTest(slug=slug), self.assertRaises(SystemExit):
                ra._slug_dir(slug)

    def test_good_slug_stays_inside_automations(self):
        d = ra._slug_dir("daily-report")
        self.assertEqual(d, ra.AUTOMATIONS_DIR / "daily-report")
        self.assertEqual(d.resolve().parent, ra.AUTOMATIONS_DIR.resolve())


if __name__ == "__main__":
    unittest.main()
