"""Tests for the token bar's counting (token_usage.py).

Run from the repo root:  python -m unittest discover tests
"""
import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import token_usage as tu  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"
NOW = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)


def ts(minutes=0, base=NOW):
    return (base + timedelta(minutes=minutes)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def prompt(text, minutes):
    return {"type": "user", "message": {"role": "user", "content": text}, "timestamp": ts(minutes)}


def tool_result(minutes):
    return {"type": "user", "timestamp": ts(minutes),
            "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}}


def reply(msg_id, minutes, inp=0, cw=0, cr=0, out=0, base=NOW):
    return {"type": "assistant", "timestamp": ts(minutes, base), "requestId": "req_" + msg_id,
            "message": {"id": msg_id, "role": "assistant", "content": [{"type": "text", "text": "hi"}],
                        "usage": {"input_tokens": inp, "cache_creation_input_tokens": cw,
                                  "cache_read_input_tokens": cr, "output_tokens": out}}}


def write_log(path: Path, entries, mode="w"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode, encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")


class SessionFlagsTests(unittest.TestCase):
    def test_new_session_gets_an_id(self):
        add, sid = tu.session_flags(["--verbose"])
        self.assertEqual(add, ["--session-id", sid])
        self.assertRegex(sid, tu._UUID_RE)

    def test_own_session_id_is_kept(self):
        self.assertEqual(tu.session_flags(["--session-id", SID]), ([], SID))
        self.assertEqual(tu.session_flags(["--session-id=" + SID]), ([], SID))

    def test_resume_with_id_uses_that_session(self):
        self.assertEqual(tu.session_flags(["--resume", SID]), ([], SID))

    def test_continue_is_unknown(self):
        self.assertEqual(tu.session_flags(["--continue"]), ([], None))
        self.assertEqual(tu.session_flags(["-r"]), ([], None))

    def test_fork_session_gets_new_id(self):
        add, sid = tu.session_flags(["--resume", SID, "--fork-session"])
        self.assertEqual(add, ["--session-id", sid])
        self.assertNotEqual(sid, SID)


class EntryTests(unittest.TestCase):
    def test_prompt_detection(self):
        self.assertTrue(tu._is_prompt(prompt("hello", 0)))
        self.assertFalse(tu._is_prompt(tool_result(0)))
        self.assertFalse(tu._is_prompt({**prompt("x", 0), "isSidechain": True}))
        self.assertFalse(tu._is_prompt({**prompt("x", 0), "isMeta": True}))
        self.assertFalse(tu._is_prompt(reply("m", 0, out=1)))

    def test_usage_from_entry(self):
        key, c = tu.usage_from_entry(reply("msg_1", 0, inp=3, cw=10, cr=100, out=7))
        self.assertEqual(key, "msg_1")
        self.assertEqual(c, {"input": 3, "cache_write": 10, "cache_read": 100, "output": 7})
        self.assertIsNone(tu.usage_from_entry(prompt("x", 0)))


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.log = self.root / "C--Users-me-home" / f"{SID}.jsonl"
        self.tracker = tu.TokenTracker(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def snap(self, sessions=None):
        return self.tracker.snapshot(sessions or {"p1": SID}, now=NOW + timedelta(hours=1))

    def test_session_last_message_and_today(self):
        write_log(self.log, [
            prompt("first", 0),
            reply("a", 1, inp=10, cw=100, cr=1000, out=20),
            tool_result(2),                       # not a new message
            reply("b", 3, inp=5, cr=1100, out=30),
            prompt("second", 10),
            reply("c", 11, inp=4, cw=50, cr=1200, out=6),
        ])
        s = self.snap()
        p = s["panels"]["p1"]
        self.assertTrue(p["found"])
        self.assertEqual(p["session"]["tokens"], 10 + 100 + 20 + 5 + 30 + 4 + 50 + 6)
        self.assertEqual(p["session"]["cache_read"], 3300)
        self.assertEqual(p["session"]["messages"], 3)
        self.assertEqual(p["last"]["tokens"], 4 + 50 + 6)
        self.assertEqual(s["today"]["tokens"], p["session"]["tokens"])
        self.assertEqual(s["date"], NOW.date().isoformat())

    def test_repeated_reply_lines_count_once(self):
        write_log(self.log, [
            prompt("hi", 0),
            reply("a", 1, inp=10, out=2),
            reply("a", 1, inp=10, out=40),  # same reply, next content block, final output count
        ])
        p = self.snap()["panels"]["p1"]
        self.assertEqual(p["session"]["tokens"], 50)
        self.assertEqual(p["session"]["messages"], 1)

    def test_new_lines_are_picked_up(self):
        write_log(self.log, [prompt("hi", 0), reply("a", 1, out=5)])
        self.assertEqual(self.snap()["panels"]["p1"]["session"]["tokens"], 5)
        # Half-written line: not counted until it is complete
        with open(self.log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(reply("b", 2, out=7))[:20])
        self.assertEqual(self.snap()["panels"]["p1"]["session"]["tokens"], 5)
        with open(self.log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(reply("b", 2, out=7))[20:] + "\n")
        self.assertEqual(self.snap()["panels"]["p1"]["session"]["tokens"], 12)

    def test_log_rewritten_at_the_same_size_is_read_again(self):
        write_log(self.log, [prompt("hi", 0), reply("a", 1, out=5)])
        self.assertEqual(self.snap()["panels"]["p1"]["session"]["tokens"], 5)
        size = self.log.stat().st_size
        write_log(self.log, [prompt("hi", 0), reply("z", 1, out=7)])  # same length, new content
        self.assertEqual(self.log.stat().st_size, size)
        st = self.log.stat()
        os.utime(self.log, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        p = self.snap()["panels"]["p1"]
        self.assertEqual(p["session"]["tokens"], 7)
        self.assertEqual(p["session"]["messages"], 1)

    def test_log_rewritten_larger_drops_the_old_counts(self):
        write_log(self.log, [prompt("hi", 0), reply("a", 1, out=5)])
        self.assertEqual(self.snap()["panels"]["p1"]["session"]["tokens"], 5)
        write_log(self.log, [prompt("hello there", 0), reply("b", 1, out=3), reply("c", 2, out=4)])
        p = self.snap()["panels"]["p1"]
        self.assertEqual(p["session"]["tokens"], 7)
        self.assertEqual(p["session"]["messages"], 2)

    def test_today_counts_only_local_today_and_all_logs(self):
        yesterday = NOW - timedelta(days=1)
        write_log(self.log, [reply("old", 0, out=1000, base=yesterday), reply("a", 0, out=5)])
        # An automation run (claude -p) in another project folder
        write_log(self.root / "other-project" / "run.jsonl", [reply("b", 0, inp=3, out=4)])
        s = self.snap()
        self.assertEqual(s["today"]["tokens"], 12)
        self.assertEqual(s["panels"]["p1"]["session"]["tokens"], 1005)

    def test_files_untouched_since_before_today_are_skipped(self):
        old = self.root / "x" / "old.jsonl"
        write_log(old, [reply("z", 0, out=99)])  # dated today, but the file is old
        two_days = time.time() - 2 * 86400
        os.utime(old, (two_days, two_days))
        self.assertEqual(self.snap({})["today"]["tokens"], 0)

    def test_same_reply_in_two_logs_counts_once_today(self):
        # Resuming can copy earlier replies into a new log
        write_log(self.log, [reply("a", 0, out=5)])
        write_log(self.root / "C--Users-me-home" / "copy.jsonl", [reply("a", 0, out=5)])
        self.assertEqual(self.snap()["today"]["tokens"], 5)

    def test_subagent_logs_count_toward_session(self):
        write_log(self.log, [prompt("go", 0), reply("a", 1, out=5)])
        write_log(self.log.with_suffix("") / "subagents" / "agent-1.jsonl", [reply("s", 2, out=8)])
        p = self.snap()["panels"]["p1"]
        self.assertEqual(p["session"]["tokens"], 13)
        self.assertEqual(p["last"]["tokens"], 13)

    def test_unknown_or_missing_session(self):
        s = self.snap({"p1": None, "p2": "99999999-2222-3333-4444-555555555555"})
        self.assertFalse(s["panels"]["p1"]["found"])
        self.assertFalse(s["panels"]["p2"]["found"])
        self.assertEqual(s["panels"]["p2"]["session"]["tokens"], 0)

    def test_missing_root(self):
        t = tu.TokenTracker(self.root / "nope")
        s = t.snapshot({"p1": SID}, now=NOW)
        self.assertEqual(s["today"]["tokens"], 0)

    def test_bad_lines_are_ignored(self):
        self.log.parent.mkdir(parents=True)
        self.log.write_text("not json\n[1,2]\n" + json.dumps(reply("a", 0, out=3)) + "\n", encoding="utf-8")
        self.assertEqual(self.snap()["panels"]["p1"]["session"]["tokens"], 3)

    def test_config_dir_env(self):
        old = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = self.tmp.name
        try:
            self.assertEqual(tu.projects_dir(), self.root / "projects")
        finally:
            if old is None:
                os.environ.pop("CLAUDE_CONFIG_DIR")
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = old


class LightTrackingTests(unittest.TestCase):
    """The tracker forgets logs it no longer needs and lists the folder only now and then."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.log = self.root / "C--Users-me-home" / f"{SID}.jsonl"
        self.other = self.root / "other-project" / "run.jsonl"
        self.tracker = tu.TokenTracker(self.root, rescan_seconds=3600)

    def tearDown(self):
        self.tmp.cleanup()

    def snap(self, sessions=None):
        return self.tracker.snapshot({} if sessions is None else sessions, now=NOW + timedelta(hours=1))

    def age(self, path, days=2):
        then = time.time() - days * 86400
        os.utime(path, (then, then))

    def test_logs_from_before_today_are_dropped_from_memory(self):
        write_log(self.other, [reply("b", 0, out=4)])
        self.assertEqual(self.snap()["today"]["tokens"], 4)
        self.assertIn(self.other, self.tracker._files)
        self.age(self.other)  # the day is over for this log
        self.assertEqual(self.snap()["today"]["tokens"], 0)
        self.assertNotIn(self.other, self.tracker._files)

    def test_open_panel_keeps_its_old_log_until_closed(self):
        write_log(self.log, [prompt("hi", 0), reply("a", 1, out=5)])
        self.age(self.log)
        p = self.snap({"p1": SID})["panels"]["p1"]
        self.assertEqual(p["session"]["tokens"], 5)
        self.assertIn(self.log, self.tracker._files)
        self.snap({})  # panel closed
        self.assertNotIn(self.log, self.tracker._files)
        self.assertNotIn(SID, self.tracker._session_paths)
        # Reopened: read again from the start, same numbers
        self.assertEqual(self.snap({"p1": SID})["panels"]["p1"]["session"]["tokens"], 5)

    def test_folder_is_listed_only_every_rescan_seconds(self):
        calls = []
        real = tu.Path.rglob

        def counting(path, pattern, *a, **kw):
            calls.append(pattern)
            return real(path, pattern, *a, **kw)

        with unittest.mock.patch.object(tu.Path, "rglob", counting):
            for _ in range(5):
                self.snap()
            self.assertEqual(len(calls), 1)
            self.tracker.rescan_seconds = 0
            self.snap()
            self.assertEqual(len(calls), 2)

    def test_new_lines_in_todays_logs_count_between_listings(self):
        write_log(self.other, [reply("b", 0, out=4)])
        self.assertEqual(self.snap()["today"]["tokens"], 4)
        write_log(self.other, [reply("c", 1, out=6)], mode="a")
        self.assertEqual(self.snap()["today"]["tokens"], 10)

    def test_new_unowned_log_joins_today_at_next_listing(self):
        self.assertEqual(self.snap()["today"]["tokens"], 0)
        write_log(self.other, [reply("b", 0, out=4)])
        self.assertEqual(self.snap()["today"]["tokens"], 0)
        self.tracker.rescan_seconds = 0
        self.assertEqual(self.snap()["today"]["tokens"], 4)

    def test_new_panel_log_counts_today_at_once(self):
        self.assertEqual(self.snap()["today"]["tokens"], 0)
        write_log(self.log, [prompt("hi", 0), reply("a", 1, out=5)])
        write_log(self.log.with_suffix("") / "subagents" / "agent-1.jsonl", [reply("s", 2, out=8)])
        s = self.snap({"p1": SID})
        self.assertEqual(s["panels"]["p1"]["session"]["tokens"], 13)
        self.assertEqual(s["today"]["tokens"], 13)

    def test_same_numbers_as_listing_every_time(self):
        write_log(self.log, [prompt("hi", 0), reply("a", 1, inp=3, cw=10, cr=50, out=5)])
        write_log(self.other, [reply("b", 0, out=4)])
        always = tu.TokenTracker(self.root, rescan_seconds=0)
        for step in range(3):
            write_log(self.log, [reply(f"x{step}", 2 + step, out=step + 1)], mode="a")
            write_log(self.other, [reply(f"y{step}", 2 + step, out=step + 2)], mode="a")
            a = self.snap({"p1": SID})
            b = always.snapshot({"p1": SID}, now=NOW + timedelta(hours=1))
            self.assertEqual(a, b)


class MultipleRootsTests(unittest.TestCase):
    """Today's total adds up every log folder, e.g. another Claude profile or WSL."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.a, self.b = base / "a", base / "b"
        write_log(self.a / "proj" / "one.jsonl", [reply("a1", 0, out=5)])
        write_log(self.b / "proj" / "two.jsonl", [reply("b1", 0, inp=2, out=3), reply("a1", 1, out=5)])

    def test_today_sums_all_roots_and_counts_a_shared_reply_once(self):
        t = tu.TokenTracker(roots=[self.a, self.b])
        s = t.snapshot({})
        self.assertEqual(s["today"]["tokens"], 10)  # 5 + (2+3); "a1" is in both folders
        self.assertEqual({x["path"] for x in s["sources"]}, {str(self.a), str(self.b)})

    def test_a_missing_root_is_ignored(self):
        t = tu.TokenTracker(roots=[self.a, Path(self.tmp.name) / "gone"])
        self.assertEqual(t.snapshot({})["today"]["tokens"], 5)

    def test_panel_session_is_found_in_any_root(self):
        write_log(self.b / "proj" / f"{SID}.jsonl", [prompt("hi", 0), reply("s1", 1, out=9)])
        t = tu.TokenTracker(roots=[self.a, self.b])
        self.assertEqual(t.snapshot({"p": SID})["panels"]["p"]["session"]["tokens"], 9)

    def test_extra_dirs_come_from_the_environment(self):
        env = {"MULTI_CLAUDE_EXTRA_LOG_DIRS": str(self.b), "CLAUDE_CONFIG_DIR": str(self.a.parent / "cfg")}
        with unittest.mock.patch.dict(os.environ, env), \
             unittest.mock.patch.object(tu, "SOURCES_FILE", Path(self.tmp.name) / "none.json"), \
             unittest.mock.patch.object(tu, "_desktop_agent_roots", return_value=[]), \
             unittest.mock.patch.object(Path, "home", return_value=Path(self.tmp.name) / "home"):
            self.assertEqual(tu.log_roots(), [self.b])

    def test_sources_file_adds_folders(self):
        cfg = Path(self.tmp.name) / "token_sources.json"
        cfg.write_text(json.dumps({"dirs": [str(self.a)]}), encoding="utf-8")
        with unittest.mock.patch.dict(os.environ, {"MULTI_CLAUDE_EXTRA_LOG_DIRS": ""}), \
             unittest.mock.patch.object(tu, "SOURCES_FILE", cfg), \
             unittest.mock.patch.object(tu, "_desktop_agent_roots", return_value=[]), \
             unittest.mock.patch.object(tu, "projects_dir", return_value=Path(self.tmp.name) / "nope"), \
             unittest.mock.patch.object(Path, "home", return_value=Path(self.tmp.name) / "home"):
            self.assertEqual(tu.log_roots(), [self.a])


class ResumeFlagsTests(unittest.TestCase):
    def test_resumes_when_the_log_exists(self):
        with tempfile.TemporaryDirectory() as d:
            write_log(Path(d) / "proj" / f"{SID}.jsonl", [prompt("hi", 0)])
            with unittest.mock.patch.object(tu, "log_roots", return_value=[Path(d)]):
                self.assertEqual(tu.resume_flags(SID), (["--resume", SID], SID))

    def test_fresh_session_with_same_id_when_no_log(self):
        with tempfile.TemporaryDirectory() as d, \
             unittest.mock.patch.object(tu, "log_roots", return_value=[Path(d)]):
            self.assertEqual(tu.resume_flags(SID), (["--session-id", SID], SID))

    def test_rejects_bad_ids(self):
        self.assertEqual(tu.resume_flags(None), ([], None))
        self.assertEqual(tu.resume_flags("../../etc/passwd"), ([], None))


if __name__ == "__main__":
    unittest.main()
