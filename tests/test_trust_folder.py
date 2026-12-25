"""trust_folder marks a folder as trusted in ~/.claude.json."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import multi_claude  # noqa: E402


class TrustFolderTests(unittest.TestCase):
    def _run(self, initial, folder):
        with tempfile.TemporaryDirectory() as home:
            cfg = Path(home) / ".claude.json"
            if initial is not None:
                cfg.write_text(json.dumps(initial), encoding="utf-8")
            with mock.patch.object(Path, "home", return_value=Path(home)):
                multi_claude.trust_folder(folder)
            return json.loads(cfg.read_text(encoding="utf-8"))

    def test_creates_entry_and_keeps_other_data(self):
        out = self._run({"theme": "dark", "projects": {"C:/a": {"x": 1}}}, "C:\\b")
        self.assertEqual(out["theme"], "dark")
        self.assertEqual(out["projects"]["C:/a"], {"x": 1})
        self.assertTrue(out["projects"]["C:/b"]["hasTrustDialogAccepted"])

    def test_missing_file(self):
        out = self._run(None, "C:\\b")
        self.assertTrue(out["projects"]["C:/b"]["hasTrustDialogAccepted"])

    def test_existing_entry_updated(self):
        out = self._run({"projects": {"C:/b": {"hasTrustDialogAccepted": False, "k": 2}}}, "C:\\b")
        self.assertEqual(out["projects"]["C:/b"], {"hasTrustDialogAccepted": True, "k": 2})

    def test_change_made_by_claude_meanwhile_is_kept(self):
        """Claude Code rewrites ~/.claude.json between our read and our swap: its change survives."""
        with tempfile.TemporaryDirectory() as home:
            cfg = Path(home) / ".claude.json"
            cfg.write_text(json.dumps({"projects": {}}), encoding="utf-8")
            real_write = Path.write_text
            calls = []

            def write_text(path, text, *a, **kw):
                calls.append(path.name)
                if len(calls) == 1:  # as our temp file is written, Claude saves its own change
                    real_write(cfg, json.dumps({"projects": {}, "numStartups": 7}), encoding="utf-8")
                return real_write(path, text, *a, **kw)

            with mock.patch.object(Path, "home", return_value=Path(home)), \
                 mock.patch.object(Path, "write_text", write_text):
                multi_claude.trust_folder("C:\\b")
            out = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(out["numStartups"], 7)
            self.assertTrue(out["projects"]["C:/b"]["hasTrustDialogAccepted"])
            self.assertEqual(len(calls), 2)
            self.assertEqual([p.name for p in Path(home).iterdir()], [".claude.json"])  # no temp left

    def test_unreadable_file_is_left_alone(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = Path(home) / ".claude.json"
            cfg.write_text("{half written", encoding="utf-8")
            with mock.patch.object(Path, "home", return_value=Path(home)), \
                 mock.patch.object(multi_claude.time, "sleep"):
                multi_claude.trust_folder("C:\\b")
            self.assertEqual(cfg.read_text(encoding="utf-8"), "{half written")


if __name__ == "__main__":
    unittest.main()
