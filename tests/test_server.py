"""HTTP-level tests for multi_claude.py: the image-paste and inject endpoints, the API token,
and the page itself. A fake PTY stands in for a real Claude session."""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

import multi_claude as mc  # noqa: E402

PNG = (b"\x89PNG\r\n\x1a\n" + b"0" * 32)


class FakePty:
    def __init__(self, alive=True):
        self.writes, self._alive = [], alive

    def write(self, data):
        self.writes.append(data)

    def isalive(self):
        return self._alive


class SpawnPty(FakePty):
    """Records how the app launched `claude`; reads end immediately."""
    last_cmd = None

    @classmethod
    def spawn(cls, cmd, cwd=None, env=None, dimensions=None):
        cls.last_cmd = cmd
        return cls()

    def read(self, size=4096):
        time.sleep(0.05)
        raise EOFError

    def setwinsize(self, rows, cols):
        pass

    def terminate(self):
        self._alive = False


SID = "11111111-2222-3333-4444-555555555555"


class ResumeTests(unittest.TestCase):
    """A reconnecting panel gets its conversation back (see resume_flags in token_usage.py)."""

    def connect(self, roots, **init):
        client = TestClient(mc.app, base_url="http://localhost")
        with mock.patch.object(mc, "PtyProcess", SpawnPty), \
             mock.patch.object(mc, "CLAUDE_CLI", "claude"), \
             mock.patch.object(mc.token_usage, "log_roots", return_value=roots), \
             mock.patch.object(mc.automation_engine, "panel_spawn_flags", return_value=[]), \
             client.websocket_connect("/ws/terminal/rp", headers={"host": "localhost"}) as ws:
            ws.send_json({"type": "init", "project_dir": tempfile.gettempdir(), **init})
            try:
                msg = ws.receive_json()
            except WebSocketDisconnect:  # no session message when the id is unknown (--continue)
                msg = None
        mc._active_ptys.pop("rp", None)
        return SpawnPty.last_cmd, msg

    def test_resumes_when_the_log_exists(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "proj").mkdir()
            (Path(d) / "proj" / f"{SID}.jsonl").write_text("{}\n")
            cmd, msg = self.connect([Path(d)], resume_session=SID)
        self.assertEqual(cmd[cmd.index("--resume") + 1], SID)
        self.assertNotIn("--session-id", cmd)
        self.assertEqual(msg, {"type": "session", "session_id": SID})

    def test_reuses_the_id_when_there_is_no_log_yet(self):
        with tempfile.TemporaryDirectory() as d:
            cmd, msg = self.connect([Path(d)], resume_session=SID)
        self.assertEqual(cmd[cmd.index("--session-id") + 1], SID)
        self.assertEqual(msg["session_id"], SID)

    def test_new_panel_gets_a_fresh_id_and_own_resume_flags_win(self):
        with tempfile.TemporaryDirectory() as d:
            cmd, msg = self.connect([Path(d)])
            self.assertIn("--session-id", cmd)
            self.assertNotEqual(msg["session_id"], SID)
            cmd, _ = self.connect([Path(d)], resume_session=SID, flags=["--continue"])
        self.assertNotIn(SID, cmd)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(mc.app, base_url="http://localhost")
        self.tok = {"X-MC-Token": mc.API_TOKEN}
        self.pty = FakePty()
        mc._active_ptys["p1"] = {"pty": self.pty, "dir": ".", "name": "t", "start": time.time()}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(mc, "PASTE_DIR", Path(tmp.name) / "pastes")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(mc._active_ptys.clear)

    def paste(self, body=PNG, ctype="image/png", panel="p1", headers=None):
        return self.client.post(f"/api/panels/{panel}/paste-image", content=body,
                                headers={"Content-Type": ctype, **(self.tok if headers is None else headers)})

    # -- page ---------------------------------------------------------------
    def test_index_embeds_the_token_and_assets_are_local(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(mc.API_TOKEN, r.text)
        self.assertNotIn("__MC_TOKEN__", r.text)
        self.assertNotIn("cdn.jsdelivr.net", r.text)
        for path in ("/static/grid.js", "/static/app.js", "/static/extras.js", "/static/app.css", "/static/vendor/xterm.min.js"):
            self.assertEqual(self.client.get(path).status_code, 200, path)

    # -- paste-image --------------------------------------------------------
    def test_paste_saves_the_image_and_types_its_path(self):
        r = self.paste()
        self.assertEqual(r.status_code, 200)
        saved = Path(r.json()["path"])
        self.assertEqual(saved.read_bytes(), PNG)
        self.assertEqual(saved.suffix, ".png")
        self.assertEqual(self.pty.writes, ["\x1b[200~" + str(saved) + " \x1b[201~"])  # no Enter

    def test_paste_rejects_bad_requests(self):
        self.assertEqual(self.paste(ctype="text/plain").status_code, 415)
        self.assertEqual(self.paste(body=b"").status_code, 400)
        self.assertEqual(self.paste(panel="nope").status_code, 404)
        self.assertEqual(self.paste(headers={}).status_code, 403)
        self.assertEqual(self.paste(headers={"X-MC-Token": "wrong"}).status_code, 403)
        self.pty._alive = False
        self.assertEqual(self.paste().status_code, 410)
        self.assertEqual(self.pty.writes, [])

    def test_paste_size_limit(self):
        with mock.patch.object(mc, "PASTE_MAX_BYTES", 10):
            self.assertEqual(self.paste().status_code, 413)

    def test_old_pastes_are_pruned(self):
        mc.PASTE_DIR.mkdir(parents=True)
        old, new = mc.PASTE_DIR / "paste-old.png", mc.PASTE_DIR / "paste-new.png"
        old.write_bytes(b"x"); new.write_bytes(b"x")
        week_ago = time.time() - 8 * 86400
        import os
        os.utime(old, (week_ago, week_ago))
        mc._prune_pastes()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    # -- inject -------------------------------------------------------------
    def test_inject_needs_the_token_and_a_sane_size(self):
        url = "/api/panels/p1/inject"
        self.assertEqual(self.client.post(url, json={"text": "hi"}).status_code, 403)
        self.assertEqual(self.client.post(url, json={"text": "hi"}, headers=self.tok).status_code, 200)
        self.assertEqual(self.pty.writes, ["hi"])
        self.assertEqual(self.client.post(url, json={"text": ""}, headers=self.tok).status_code, 400)
        big = {"text": "x" * (mc.INJECT_MAX_CHARS + 1)}
        self.assertEqual(self.client.post(url, json=big, headers=self.tok).status_code, 413)
        self.assertEqual(self.client.post("/api/panels/zz/inject", json={"text": "a"},
                                          headers=self.tok).status_code, 404)

    # -- every write route needs the token ---------------------------------
    def test_queue_and_restart_need_the_token(self):
        url = "/api/panels/p1/queue"
        with mock.patch.object(mc.os, "execv") as execv:
            self.assertEqual(self.client.post("/restart").status_code, 403)
            self.assertEqual(self.client.post("/restart", headers={"X-MC-Token": "wrong"}).status_code, 403)
        execv.assert_not_called()
        self.assertEqual(self.client.post(url, json={"text": "hi"}).status_code, 403)
        self.assertNotIn("p1", mc._panel_queues)
        r = self.client.post(url, json={"text": "hi"}, headers=self.tok)
        self.assertEqual(r.status_code, 200)
        self.addCleanup(mc._panel_queues.pop, "p1", None)
        self.assertEqual(self.client.delete(url).status_code, 403)
        self.assertEqual(len(mc._panel_queues["p1"]), 1)
        self.assertEqual(self.client.delete(url, headers=self.tok).status_code, 200)
        self.assertEqual(len(mc._panel_queues["p1"]), 0)

    def test_automation_write_routes_need_the_token(self):
        routes = [("post", "/api/automations/build"), ("post", "/api/automations"),
                  ("post", "/api/automations/sync-schedules"), ("put", "/api/automations/no-such-auto"),
                  ("delete", "/api/automations/no-such-auto"), ("post", "/api/automations/no-such-auto/run"),
                  ("post", "/api/automations/no-such-auto/approve"),
                  ("post", "/api/automations/no-such-auto/skip"),
                  ("post", "/api/automations/no-such-auto/runs/20261225-120000-abcd/stop")]
        with mock.patch.object(mc.automation_engine, "write_config") as write, \
             mock.patch.object(mc.automation_engine, "start_run") as start, \
             mock.patch.object(mc.automation_engine, "_launch") as launch:
            for method, url in routes:
                for headers in ({}, {"X-MC-Token": "wrong"}):
                    r = getattr(self.client, method)(url, headers=headers)
                    self.assertEqual(r.status_code, 403, f"{method} {url} {headers}")
        write.assert_not_called()
        start.assert_not_called()
        launch.assert_not_called()
        # With the token the request gets past the check (this automation does not exist).
        self.assertEqual(self.client.delete("/api/automations/no-such-auto", headers=self.tok).status_code, 404)
        # Reading needs no token.
        self.assertEqual(self.client.get("/api/automations").status_code, 200)

    def test_automation_routes_fail_closed_without_a_checker(self):
        with mock.patch.object(mc.automation_engine, "_token_check", None):
            r = self.client.delete("/api/automations/no-such-auto", headers=self.tok)
        self.assertEqual(r.status_code, 403)

    # -- origin guard still applies to the new routes -----------------------
    def test_other_websites_are_refused(self):
        r = self.client.post("/api/panels/p1/paste-image", content=PNG,
                             headers={"Content-Type": "image/png", "Origin": "http://evil.example", **self.tok})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.pty.writes, [])

    # -- tokens -------------------------------------------------------------
    def test_tokens_endpoint_lists_sources(self):
        with mock.patch.object(mc, "_token_tracker", mc.token_usage.TokenTracker(roots=[Path(tempfile.gettempdir())])):
            data = self.client.get("/api/tokens").json()
        self.assertIn("today", data)
        self.assertEqual(len(data["sources"]), 1)


if __name__ == "__main__":
    unittest.main()
