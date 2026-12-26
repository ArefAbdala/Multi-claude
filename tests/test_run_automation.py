"""Tests for run_automation.py, the standalone runner Windows Task Scheduler calls."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


# A stand-in for `claude -p`: prints one stream-json line, then keeps running (like a long job).
FAKE_CLAUDE = (
    "import json, os, sys, time\n"
    "sys.stdin.read()\n"
    "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's', 'pid': os.getpid()}), flush=True)\n"
    "time.sleep(60)\n"
)


class RunFailsPartwayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        auto = self.dir / "demo"
        auto.mkdir()
        (auto / "automation.json").write_text(json.dumps({"name": "Demo", "timeout_minutes": 5}))
        (auto / "prompt.md").write_text("Say hi\n")
        for patcher in (mock.patch.object(ra, "AUTOMATIONS_DIR", self.dir),
                        mock.patch.object(ra, "_claude_cmd", return_value=[sys.executable, "-c", FAKE_CLAUDE])):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_claude_is_stopped_and_the_run_recorded(self):
        child = {}

        def broken_format(ev, meta):
            child["pid"] = ev.get("pid")
            raise RuntimeError("log line could not be handled")

        with mock.patch.object(ra, "_format_event", broken_format):
            self.assertEqual(ra.run_automation("demo"), 1)
        meta_file, = (self.dir / "demo" / "runs").glob("*.json")
        meta = json.loads(meta_file.read_text())
        self.assertEqual(meta["status"], "failed")
        self.assertIsNotNone(meta["exit_code"])          # was saved empty before
        self.assertIn("could not be handled", meta["error"])
        self.assertFalse(ra._lock_path("demo").exists())  # lock released
        import automation_engine
        self.assertFalse(automation_engine._pid_alive(child["pid"]))  # claude did not keep running

    def test_second_run_is_skipped_while_the_lock_is_held(self):
        self.assertTrue(ra._acquire_lock("demo", "other"))
        self.addCleanup(ra._release_lock, "demo")
        with mock.patch.object(ra.subprocess, "Popen") as popen:
            self.assertEqual(ra.run_automation("demo"), 0)
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
