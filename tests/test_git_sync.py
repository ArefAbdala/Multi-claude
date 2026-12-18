"""/git-status must never say "synced" when it could not compare with a remote."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import multi_claude as mc  # noqa: E402


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
                   cwd=cwd, check=True, capture_output=True)


class GitStatusTests(unittest.TestCase):
    def status(self, repo):
        with mock.patch.object(mc, "GIT_REPO_DIR", Path(repo)):
            return TestClient(mc.app, base_url="http://localhost").get("/git-status?force=true").json()

    def test_no_upstream_is_an_error_not_synced(self):
        with tempfile.TemporaryDirectory() as d:
            git(d, "init", "-q")
            git(d, "commit", "--allow-empty", "-q", "-m", "x")
            r = self.status(d)
            self.assertIsNone(r["synced"])
            self.assertIn("upstream", r["error"])

    def test_synced_then_ahead(self):
        with tempfile.TemporaryDirectory() as d:
            remote, local = Path(d, "remote.git"), Path(d, "local")
            git(d, "init", "-q", "--bare", str(remote))
            git(d, "clone", "-q", str(remote), str(local))
            git(local, "commit", "--allow-empty", "-q", "-m", "one")
            git(local, "push", "-q", "-u", "origin", "HEAD")
            r = self.status(local)
            self.assertTrue(r["synced"], r)
            git(local, "commit", "--allow-empty", "-q", "-m", "two")
            r = self.status(local)
            self.assertEqual((r["ahead"], r["behind"], r["synced"]), (1, 0, False))

    def test_fetch_failure_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            remote, local = Path(d, "remote.git"), Path(d, "local")
            git(d, "init", "-q", "--bare", str(remote))
            git(d, "clone", "-q", str(remote), str(local))
            git(local, "commit", "--allow-empty", "-q", "-m", "one")
            git(local, "push", "-q", "-u", "origin", "HEAD")
            git(local, "remote", "set-url", "origin", str(Path(d, "gone.git")))
            r = self.status(local)
            self.assertIsNone(r["synced"])
            self.assertIn("fetch failed", r["error"])


if __name__ == "__main__":
    unittest.main()
