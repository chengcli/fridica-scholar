"""Serve a private review session on this computer, without a file server."""

import json
import os
import secrets
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import article, progress, zotero

_MARKER = "<!doctype html>\n<!-- fridica-scholar review actions -->\n"
_CSP = (
    "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; "
    "style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; "
    "img-src 'self' data:"
)


def _json(value):
    return "application/json", json.dumps(value, allow_nan=False).encode()


class _Handler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *args):
        # Even a successful request line contains the session capability.
        pass

    def _send(self, status, media, body):
        self.send_response_only(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", _CSP)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        # Never echo request details, local paths or exception messages.
        self._send(code, *_json({"error": self.responses.get(code, ("Request failed",))[0]}))

    def _request(self):
        server = self.server
        if self.headers.get_all("Host") != [server.authority]:
            return self.send_error(403)
        origins = self.headers.get_all("Origin")
        if (self.command == "POST" or origins) and origins != ["http://" + server.authority]:
            return self.send_error(403)
        if not self.path.startswith(server.prefix):
            return self.send_error(404)
        path = self.path[len(server.prefix) - 1 :]
        if any(c in path for c in "?#%\\") or ".." in path.split("/"):
            return self.send_error(404)
        try:
            if self.command == "GET":
                response = server.app.get(path)
            else:
                if self.headers.get_content_type() != "application/json":
                    return self.send_error(415)
                lengths = self.headers.get_all("Content-Length", [])
                if len(lengths) != 1 or "Transfer-Encoding" in self.headers:
                    return self.send_error(400)
                size = int(lengths[0])
                if size > 8192:
                    return self.send_error(413)
                if size < 1:
                    return self.send_error(400)
                data = self.rfile.read(size)
                if len(data) != size:
                    return self.send_error(400)
                value = json.loads(
                    data.decode("utf-8"),
                    object_pairs_hook=article._object,
                    parse_float=article._number,
                    parse_constant=article._number,
                )
                if not isinstance(value, dict):
                    return self.send_error(400)
                response = _json(server.app.post(path, value))
        except (KeyError, FileNotFoundError):
            return self.send_error(404)
        except (ValueError, RecursionError):
            return self.send_error(400)
        except Exception:  # noqa: BLE001
            # The default HTTP server logs uncaught errors with private request details.
            return self.send_error(500)
        self._send(200, *response)

    do_GET = do_POST = _request


@contextmanager
def server(folder, app, port=0):
    """Publish a private launcher for the lifetime of the loopback listener."""
    launcher = folder / "review-actions.html"
    with ThreadingHTTPServer(("127.0.0.1", port), _Handler) as http:
        http.launcher = launcher
        http.app = app
        http.authority = f"127.0.0.1:{http.server_port}"
        http.prefix = f"/{secrets.token_urlsafe(32)}/"
        url = f"http://{http.authority}{http.prefix}"
        page = (
            _MARKER
            + '<meta charset="utf-8"><meta name="referrer" content="no-referrer">'
            + f'<meta http-equiv="refresh" content="0;url={url}">'
            + "<title>Scholar review</title>"
            + f'<a href="{url}">Open the local Scholar review</a>'
        ).encode()
        with progress._lock(folder):
            if os.path.lexists(launcher) and not progress._generated(launcher, _MARKER):
                raise ValueError("Move the existing non-Scholar review-actions.html first")
            zotero.write_private(launcher, page)
        try:
            yield http
        finally:
            # A later session in the same profile may own the launcher now.
            with suppress(OSError, ValueError), progress._lock(folder):
                if article._read(launcher, len(page)) == page:
                    launcher.unlink()


def serve(folder, app, port=0):
    with server(folder, app, port) as http:
        print(f"Open {http.launcher} to review papers on this computer.", flush=True)
        http.serve_forever()
