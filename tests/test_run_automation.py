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


class ReadConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        patcher = mock.patch.object(ra, "AUTOMATIONS_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, slug, config_text, prompt=None):
        d = self.dir / slug
        d.mkdir()
        (d / "automation.json").write_text(config_text, encoding="utf-8")
        if prompt is not None:
            (d / "prompt.md").write_text(prompt, encoding="utf-8")

    def test_defaults_fill_what_the_file_leaves_out(self):
        self.make("demo", json.dumps({"model": "opus"}), "Do it\n")
        cfg = ra.read_config("demo")
        self.assertEqual(cfg["model"], "opus")
        self.assertEqual(cfg["name"], "demo")
        self.assertEqual(cfg["timeout_minutes"], ra.DEFAULTS["timeout_minutes"])
        self.assertEqual(cfg["prompt"], "Do it\n")
        self.assertEqual(cfg["slug"], "demo")
        self.assertEqual(cfg["_base"], ra.ROOT)

    def test_missing_prompt_is_empty_and_unescaped_backslashes_are_tolerated(self):
        self.make("demo", '{"cwd": "C:\\Users\\you\\proj"}')  # single backslashes: not valid JSON
        cfg = ra.read_config("demo")
        self.assertEqual(cfg["cwd"], "C:\\Users\\you\\proj")
        self.assertEqual(cfg["prompt"], "")

    def test_a_file_that_is_not_an_object_keeps_the_defaults(self):
        self.make("demo", "[1, 2]")
        self.assertEqual(ra.read_config("demo")["model"], ra.DEFAULTS["model"])

    def test_a_file_cannot_change_where_relative_paths_start(self):
        self.make("demo", json.dumps({"_base": "/elsewhere"}))
        self.assertEqual(ra.read_config("demo")["_base"], ra.ROOT)

    def test_missing_automation_exits(self):
        with self.assertRaises(SystemExit):
            ra.read_config("nothing-here")

    def test_list_slugs_finds_only_valid_folders_with_a_config(self):
        self.make("good", "{}")
        (self.dir / "no-config").mkdir()
        self.make("Bad_Name", "{}")
        with mock.patch.object(ra, "_external_repo_dirs", return_value=[]):
            self.assertEqual(ra.list_slugs(), ["good"])


class LockFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "demo").mkdir()
        patcher = mock.patch.object(ra, "AUTOMATIONS_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_take_refuse_release_take_again(self):
        self.assertTrue(ra._acquire_lock("demo", "r1"))
        data = json.loads(ra._lock_path("demo").read_text())
        self.assertEqual((data["pid"], data["run_id"]), (__import__("os").getpid(), "r1"))
        self.assertFalse(ra._acquire_lock("demo", "r2"))
        ra._release_lock("demo")
        self.assertFalse(ra._lock_path("demo").exists())
        self.assertTrue(ra._acquire_lock("demo", "r3"))
        ra._release_lock("demo")
        ra._release_lock("demo")  # releasing twice is harmless

    def test_lock_of_an_exited_process_is_taken_over(self):
        import subprocess
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        ra._lock_path("demo").write_text(json.dumps({"pid": p.pid, "run_id": "old"}))
        self.assertTrue(ra._acquire_lock("demo", "new"))
        self.assertEqual(json.loads(ra._lock_path("demo").read_text())["run_id"], "new")


class SkipTests(unittest.TestCase):
    """Runs that must not start: nothing is launched and no lock is left."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        patcher = mock.patch.object(ra, "AUTOMATIONS_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def check(self, cfg, prompt="Say hi\n", trigger="manual", code=0):
        d = self.dir / "demo"
        d.mkdir(exist_ok=True)
        (d / "automation.json").write_text(json.dumps(cfg))
        (d / "prompt.md").write_text(prompt)
        with mock.patch.object(ra.subprocess, "Popen") as popen, mock.patch("sys.stderr"):
            self.assertEqual(ra.run_automation("demo", trigger), code)
        popen.assert_not_called()
        self.assertFalse(ra._lock_path("demo").exists())

    def test_empty_prompt_fails(self):
        self.check({}, prompt="  \n", code=1)

    def test_disabled(self):
        self.check({"enabled": False})

    def test_high_impact_waits_for_approval_when_scheduled(self):
        self.check({"high_impact": True}, trigger="schedule")

    def test_panel_target_needs_the_app(self):
        self.check({"target": {"panel": "main"}})

    def test_missing_working_folder_fails(self):
        self.check({"cwd": str(self.dir / "does-not-exist")}, code=1)


class ScheduleCommandTests(unittest.TestCase):
    """The schtasks command each schedule turns into."""

    def test_every_minutes(self):
        cmd = ra._build_register_cmd("demo", {"every_minutes": 15})
        self.assertEqual(cmd[-4:], ["/SC", "MINUTE", "/MO", "15"])
        self.assertEqual(cmd[cmd.index("/TN") + 1], "MultiClaude-demo")
        self.assertIn("demo --trigger schedule", cmd[cmd.index("/TR") + 1])

    def test_daily_and_some_days(self):
        self.assertEqual(ra._build_register_cmd("d", {"daily_at": "07:30"})[-4:], ["/SC", "DAILY", "/ST", "07:30"])
        cmd = ra._build_register_cmd("d", {"daily_at": "09:00", "days": ["mon", "wed", "fri"]})
        self.assertEqual(cmd[-6:], ["/SC", "WEEKLY", "/D", "MON,WED,FRI", "/ST", "09:00"])

    def test_unknown_schedule(self):
        self.assertIsNone(ra._build_register_cmd("d", {"cron": "* * * * *"}))


class FormatEventTests(unittest.TestCase):
    def test_result_sets_status_fields(self):
        meta = {}
        lines = ra._format_event({"type": "result", "subtype": "success", "num_turns": 3,
                                  "total_cost_usd": 0.0123, "result": "done"}, meta)
        self.assertEqual(meta["result"], "done")
        self.assertFalse(meta["is_error"])
        self.assertIn("3 turns", lines[0])
        meta = {}
        ra._format_event({"type": "result", "subtype": "error_max_turns", "result": ""}, meta)
        self.assertTrue(meta["is_error"])

    def test_text_tool_calls_and_errors(self):
        meta = {}
        ev = {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "line one\nline two"},
            {"type": "tool_use", "name": "Bash", "input": {"command": "ls -la"}}]}}
        self.assertEqual(ra._format_event(ev, meta), ["line one", "line two", "→ Bash: ls -la"])
        ev = {"type": "user", "message": {"content": [
            {"type": "tool_result", "is_error": True, "content": [{"type": "text", "text": "boom"}]}]}}
        self.assertEqual(ra._format_event(ev, meta), ["  ✗ boom"])
        self.assertEqual(ra._format_event({"type": "other"}, meta), [])


if __name__ == "__main__":
    unittest.main()
