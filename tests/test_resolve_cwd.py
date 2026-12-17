"""Tests for how automations pick their working folder (cwd).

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
import run_automation  # noqa: E402


class ResolveCwdTests(unittest.TestCase):
    def test_relative_without_base_uses_root(self):
        self.assertEqual(ae._resolve_cwd("sub"), (ae.ROOT / "sub").resolve())

    def test_dot_with_base_is_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.assertEqual(ae._resolve_cwd(".", base), base.resolve())

    def test_relative_with_base_joins_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.assertEqual(ae._resolve_cwd("sub", base), (base / "sub").resolve())

    def test_absolute_ignores_base(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as other:
            self.assertEqual(ae._resolve_cwd(other, Path(tmp)), Path(other).resolve())

    def test_empty_means_dot(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ae._resolve_cwd("", Path(tmp)), Path(tmp).resolve())

    def test_home_dir_is_expanded(self):
        self.assertEqual(ae._resolve_cwd("~", Path("/unused")), Path.home().resolve())

    def test_runner_shares_the_engine_copy(self):
        # The standalone runner must resolve folders exactly like the server.
        self.assertIs(run_automation._resolve_cwd, ae._resolve_cwd)


def _write_automation(folder: Path, cwd: str = ".") -> None:
    folder.mkdir(parents=True)
    (folder / "automation.json").write_text(json.dumps({
        "name": folder.name, "enabled": False, "cwd": cwd, "model": "sonnet",
        "permission_mode": "dontAsk", "high_impact": False, "schedule": None,
        "target": "headless", "timeout_minutes": 1,
    }), encoding="utf-8")
    (folder / "prompt.md").write_text("probe\n", encoding="utf-8")


class StartRunCwdTests(unittest.TestCase):
    """A headless run must start in the folder that the automation's own repo resolves to."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = Path(tmp.name)
        self.root = ws / "multi-claude"
        self.sibling = ws / "sibling"
        _write_automation(self.root / "automations" / "home-probe")
        _write_automation(self.sibling / "automations" / "probe")

        self.launched = []
        for name, value in {
            "ROOT": self.root,
            "AUTOMATIONS_DIR": self.root / "automations",
            "_claude_cli": "claude",
            "_launch": lambda slug, run_id, meta, prompt, cmd, cwd, *rest: self.launched.append(cwd),
        }.items():
            patcher = mock.patch.object(ae, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_home_automation_runs_in_root(self):
        meta = ae.start_run("home-probe", "manual")
        self.assertEqual(self.launched, [self.root.resolve()])
        self.assertEqual(meta["cwd"], str(self.root.resolve()))

    def test_sibling_automation_runs_in_its_own_repo(self):
        meta = ae.start_run("sibling--probe", "manual")
        self.assertEqual(self.launched, [self.sibling.resolve()])
        self.assertEqual(meta["cwd"], str(self.sibling.resolve()))


if __name__ == "__main__":
    unittest.main()
