"""Tests for the check that keeps other websites away from the local server.

Run from the repo root:  python -m unittest discover tests
"""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from origin_guard import OriginGuard, is_allowed  # noqa: E402


class IsAllowedTests(unittest.TestCase):
    def test_own_page_on_localhost(self):
        self.assertTrue(is_allowed("localhost:8765", "http://localhost:8765"))

    def test_own_page_on_127(self):
        self.assertTrue(is_allowed("127.0.0.1:8765", "http://127.0.0.1:8765"))

    def test_other_port_passed_with_flag(self):
        self.assertTrue(is_allowed("localhost:8766", "http://localhost:8766"))

    def test_case_is_ignored(self):
        self.assertTrue(is_allowed("LocalHost:8765", "http://localhost:8765"))

    def test_missing_origin_from_local_client_is_allowed(self):
        self.assertTrue(is_allowed("127.0.0.1:8765", None))

    def test_other_website_is_refused(self):
        self.assertFalse(is_allowed("localhost:8765", "https://evil.example"))

    def test_other_local_port_is_refused(self):
        self.assertFalse(is_allowed("localhost:8765", "http://localhost:3000"))

    def test_mixed_loopback_names_are_refused(self):
        self.assertFalse(is_allowed("localhost:8765", "http://127.0.0.1:8765"))

    def test_https_scheme_is_refused(self):
        self.assertFalse(is_allowed("localhost:8765", "https://localhost:8765"))

    def test_null_origin_is_refused(self):
        self.assertFalse(is_allowed("localhost:8765", "null"))

    def test_lookalike_origin_is_refused(self):
        self.assertFalse(is_allowed("localhost:8765", "http://localhost:8765.evil.example"))

    def test_dns_rebinding_host_is_refused(self):
        # A rebinding page is same-origin with itself, so only Host gives it away.
        self.assertFalse(is_allowed("evil.example:8765", "http://evil.example:8765"))
        self.assertFalse(is_allowed("evil.example:8765", None))

    def test_missing_host_is_refused(self):
        self.assertFalse(is_allowed(None, None))

    def test_ipv6_loopback(self):
        self.assertTrue(is_allowed("[::1]:8765", "http://[::1]:8765"))


def _scope(kind, host="localhost:8765", origin=None):
    headers = []
    if host is not None:
        headers.append((b"host", host.encode()))
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    return {"type": kind, "path": "/ws/terminal/abc", "headers": headers}


def _call(scope):
    """Run the guard around a stub app; return (inner_app_called, messages_sent)."""
    called = []
    sent = []

    async def inner(scope, receive, send):
        called.append(True)

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)

    asyncio.run(OriginGuard(inner)(scope, receive, send))
    return bool(called), sent


class MiddlewareTests(unittest.TestCase):
    def test_websocket_from_own_page_reaches_app(self):
        called, sent = _call(_scope("websocket", origin="http://localhost:8765"))
        self.assertTrue(called)
        self.assertEqual(sent, [])

    def test_websocket_from_other_site_is_closed_before_accept(self):
        called, sent = _call(_scope("websocket", origin="https://evil.example"))
        self.assertFalse(called)
        self.assertEqual(sent, [{"type": "websocket.close", "code": 1008}])

    def test_http_post_from_other_site_gets_403(self):
        called, sent = _call(_scope("http", origin="https://evil.example"))
        self.assertFalse(called)
        self.assertEqual(sent[0]["type"], "http.response.start")
        self.assertEqual(sent[0]["status"], 403)

    def test_http_with_rebinding_host_gets_403(self):
        called, sent = _call(_scope("http", host="evil.example:8765"))
        self.assertFalse(called)
        self.assertEqual(sent[0]["status"], 403)

    def test_lifespan_passes_through(self):
        called, _ = _call({"type": "lifespan"})
        self.assertTrue(called)


if __name__ == "__main__":
    unittest.main()
