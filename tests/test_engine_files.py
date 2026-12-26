"""Lock files, process checks and crash-safe writes shared by the server and run_automation.py."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import automation_engine as ae  # noqa: E402


def dead_pid() -> int:
    """The id of a process that has already exited."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


class PidAliveTests(unittest.TestCase):
    def test_this_process_is_alive(self):
        self.assertTrue(ae._pid_alive(os.getpid()))

    def test_running_child_is_alive_and_not_interrupted(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            for _ in range(3):
                self.assertTrue(ae._pid_alive(p.pid))
            self.assertIsNone(p.poll())  # the check must not stop it (os.kill(pid, 0) sent Ctrl+C on Windows)
        finally:
            p.kill()
            p.wait()

    def test_exited_process_and_bad_ids(self):
        self.assertFalse(ae._pid_alive(dead_pid()))
        for pid in (0, -1, None, "123", True, 1.5):
            self.assertFalse(ae._pid_alive(pid), pid)


class LockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lock = Path(tmp.name) / ".running.lock"

    def test_second_taker_is_refused_while_the_holder_lives(self):
        self.assertTrue(ae.acquire_lock(self.lock, "r1"))
        self.assertFalse(ae.acquire_lock(self.lock, "r2"))
        self.assertEqual(json.loads(self.lock.read_text())["run_id"], "r1")

    def test_lock_of_a_dead_process_is_taken_over(self):
        self.lock.write_text(json.dumps({"pid": dead_pid(), "run_id": "old"}))
        self.assertTrue(ae.acquire_lock(self.lock, "new"))
        self.assertEqual(json.loads(self.lock.read_text())["run_id"], "new")
        self.assertEqual(list(self.lock.parent.iterdir()), [self.lock])  # no takeover file left

    def test_old_corrupt_lock_is_taken_over_but_a_fresh_one_waits(self):
        self.lock.write_text("{")
        self.assertFalse(ae.acquire_lock(self.lock, "r1"))  # maybe still being written
        old = time.time() - 60
        os.utime(self.lock, (old, old))
        self.assertTrue(ae.acquire_lock(self.lock, "r1"))

    def _race(self, n=16):
        go = threading.Barrier(n)
        wins = []

        def take(i):
            go.wait()
            if ae.acquire_lock(self.lock, f"r{i}"):
                wins.append(i)

        threads = [threading.Thread(target=take, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return wins

    def test_runs_starting_together_get_one_lock(self):
        for _ in range(5):
            self.lock.unlink(missing_ok=True)
            self.assertEqual(len(self._race()), 1)

    def test_one_taker_wins_a_stale_lock(self):
        for _ in range(5):
            self.lock.write_text(json.dumps({"pid": dead_pid(), "run_id": "old"}))
            self.assertEqual(len(self._race()), 1)


class AtomicWriteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        patcher = mock.patch.object(ae, "AUTOMATIONS_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_write_config_and_state_round_trip(self):
        ae.write_config("demo", dict(ae.DEFAULTS, name="Demo", prompt="Say hi"))
        ae._write_state("demo", {"last_run": 1})
        self.assertEqual(json.loads((self.dir / "demo" / "automation.json").read_text())["name"], "Demo")
        self.assertEqual((self.dir / "demo" / "prompt.md").read_text(), "Say hi\n")
        self.assertEqual(ae._read_state("demo"), {"last_run": 1})
        self.assertEqual(sorted(p.name for p in (self.dir / "demo").iterdir()),
                         [".state.json", "automation.json", "prompt.md"])

    def test_crash_mid_write_keeps_the_old_file(self):
        ae.write_config("demo", dict(ae.DEFAULTS, name="Old", prompt="p"))
        ae._write_state("demo", {"v": 1})
        with mock.patch.object(ae.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                ae.write_config("demo", dict(ae.DEFAULTS, name="New", prompt="p"))
            with self.assertRaises(OSError):
                ae._write_state("demo", {"v": 2})
        self.assertEqual(json.loads((self.dir / "demo" / "automation.json").read_text())["name"], "Old")
        self.assertEqual(ae._read_state("demo"), {"v": 1})
        self.assertFalse([p for p in (self.dir / "demo").iterdir() if p.name.endswith(".tmp")])


if __name__ == "__main__":
    unittest.main()
