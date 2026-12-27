"""Use a synthetic review app and ephemeral local ports, never a Zotero profile."""

import io
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from unittest.mock import Mock

from fridica_scholar import review_http, zotero


class ReviewHTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / zotero.JOBS
        self.folder.mkdir()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.app = Mock()
        self.app.get.return_value = ("text/html; charset=utf-8", b"private review")
        self.app.post.return_value = {"saved": True}

    def start(self):
        http = self.stack.enter_context(review_http.server(self.folder, self.app))
        self.origin = "http://" + http.authority
        self.http = http
        thread = Thread(target=http.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.stack.callback(thread.join)
        self.stack.callback(http.shutdown)

    def request(self, path, *, body=None, headers=None, status=200):
        conn = HTTPConnection(*self.http.server_address, timeout=3)
        try:
            conn.request("GET" if body is None else "POST", path, body=body, headers=headers or {})
            response = conn.getresponse()
            content = response.read()
            self.assertEqual(response.status, status)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
            self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
            self.assertNotIn("Access-Control-Allow-Origin", response.headers)
            return content
        finally:
            conn.close()

    def test_local_session_has_owner_only_launcher_and_no_request_log(self):
        self.start()
        http = self.http
        self.assertEqual(http.server_address[0], "127.0.0.1")
        if os.name == "posix":
            self.assertEqual(http.launcher.stat().st_mode & 0o077, 0)
        self.assertIn(f'href="{self.origin}{http.prefix}"', http.launcher.read_text())
        with redirect_stderr(io.StringIO()) as log:
            self.assertEqual(self.request(http.prefix), b"private review")
            self.app.get.assert_called_once_with("/")
            result = self.request(
                http.prefix + "decision",
                body='{"note":"α"}'.encode(),
                headers={"Content-Type": "application/json; charset=UTF-8", "Origin": self.origin},
            )
            self.assertEqual(json.loads(result), {"saved": True})
            self.app.post.assert_called_once_with("/decision", {"note": "α"})
            self.app.get.side_effect = ValueError("private path")
            self.assertNotIn(b"private", self.request(http.prefix, status=400))
            self.app.get.side_effect = KeyError("private path")
            self.assertNotIn(b"private", self.request(http.prefix, status=404))
            self.app.get.side_effect = RuntimeError("private path")
            self.assertNotIn(b"private", self.request(http.prefix, status=500))
        self.assertEqual(log.getvalue(), "")
        self.stack.close()
        self.assertFalse(http.launcher.exists())

    def test_host_origin_capability_and_json_checks_precede_dispatch(self):
        self.start()
        path = self.http.prefix + "decision"
        self.request("/", status=404)
        self.request(self.http.prefix + "../input.pdf", status=404)
        self.request(self.http.prefix + "%2e%2e/input.pdf", status=404)
        self.request(path, headers={"Host": "wrong.invalid"}, status=403)
        self.request(path, headers={"Origin": "null"}, status=403)
        headers = {"Content-Type": "application/json"}
        self.request(path, body=b"{}", headers=headers, status=403)
        for origin in ("null", "http://wrong.invalid", "http://127.0.0.1"):
            self.request(path, body=b"{}", headers=headers | {"Origin": origin}, status=403)
        headers["Origin"] = self.origin
        self.request("/decision", body=b"{}", headers=headers, status=404)
        self.request(path, body=b"{}", headers={"Origin": self.origin}, status=415)
        self.request(path, body=b" " * 8193, headers=headers, status=413)
        for body in (b"[]", b"{", b"\xff", b'{"x":1,"x":2}', b'{"x":NaN}'):
            self.request(path, body=body, headers=headers, status=400)
        self.assertFalse(self.app.mock_calls)

    def test_launcher_does_not_clobber_notes_or_superseding_session(self):
        launcher = self.folder / "review-actions.html"
        launcher.write_text("user notes")
        with self.assertRaises(ValueError), review_http.server(self.folder, self.app):
            self.fail("unexpected listener")
        self.assertEqual(launcher.read_text(), "user notes")
        launcher.unlink()
        with review_http.server(self.folder, self.app) as earlier:
            later = self.stack.enter_context(review_http.server(self.folder, self.app))
            self.assertNotEqual(earlier.prefix, later.prefix)
        self.assertIn(later.prefix, launcher.read_text())
        launcher.write_text("new user notes")
        self.stack.close()
        self.assertEqual(launcher.read_text(), "new user notes")
