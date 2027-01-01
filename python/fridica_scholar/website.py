"""Local Scholar website. The private launch URL belongs to the workstation owner."""

import argparse
import json
import os
import secrets
import sys
import threading
from contextlib import contextmanager
from http.client import HTTPException
from http.server import ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path

from . import article, models, review_http, semantic, web_pages, zotero
from .library import Library, LibraryError
from .query_encoder import PipeEncoder
from .web_progress import Companion, Dashboard
from .web_search import Catalogue

_ASSETS = {
    "": ("text/html; charset=utf-8", "website.html"),
    "site.js": ("text/javascript; charset=utf-8", "website.js"),
    "site.css": ("text/css; charset=utf-8", "website.css"),
    "curate.js": ("text/javascript; charset=utf-8", "website_curate.js"),
    "review/": ("text/html; charset=utf-8", "review_ui.html"),
    "review/app.js": ("text/javascript; charset=utf-8", "review_ui.js"),
}
_POLICY = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; connect-src 'self'; img-src 'self' blob: data:; frame-src 'self'; "
)


class _Handler(review_http._Handler):
    def _send(self, status, media, body):
        self.send_response_only(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        frames = "'self'" if self.path.startswith(self.server.prefix + "review/") else "'none'"
        self.send_header("Content-Security-Policy", _POLICY + "frame-ancestors " + frames)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _request(self):
        server = self.server
        if self.headers.get_all("Host") != [server.authority]:
            return self.send_error(403)
        private = self.path.startswith(server.prefix)
        scope = server.private if private else server.public
        if scope is None:
            return self.send_error(404)
        path = self.path[len(server.prefix) if private else 1 :]
        write = self.command == "POST"
        origins = self.headers.get_all("Origin")
        if (write or origins) and origins != ["http://" + server.authority]:
            return self.send_error(403)
        if any(x in path for x in ("..", "%", "?", "#", "\\")) or (
            path.startswith("review/") and not private
        ):
            return self.send_error(404)
        try:
            data = {}
            raw = None
            if write:
                if self.headers.get_content_type() != "application/json":
                    return self.send_error(415)
                if (
                    len(self.headers.get_all("Content-Length", [])) != 1
                    or "Transfer-Encoding" in self.headers
                ):
                    return self.send_error(400)
                length = int(self.headers["Content-Length"])
                if not 1 <= length <= 16384:
                    return self.send_error(413)
                raw = self.rfile.read(length)
                data = json.loads(
                    raw, object_pairs_hook=article._object, parse_constant=article._number
                )
                if not isinstance(data, dict):
                    raise ValueError
            if not write and path in _ASSETS:
                media, name = _ASSETS[path]
                return self._send(200, media, files("fridica_scholar").joinpath(name).read_bytes())
            if not write and path == "session":
                result = {
                    "private": private,
                    "dashboard": private and bool(server.dashboard),
                    "library": private and bool(server.shelf),
                    "curator": private and bool(server.desk),
                    "profiles": private and bool(server.dashboard and server.dashboard.curator),
                }
            elif (
                private
                and (route := web_pages.ROUTES.get(path))
                and route[0] == write
                and getattr(server, route[1])
            ):
                try:
                    result = route[2](getattr(server, route[1]), data)
                except LibraryError as exc:
                    if exc.status not in (400, 403, 404, 409, 429):
                        raise
                    # The owner needs the service's reason for a refused decision.
                    reason = str(exc).split(": ", 1)[-1][:300]
                    return self._send(exc.status, *review_http._json({"error": reason}))
            elif write and path == "search":
                result = scope.search(data["query"])
            elif write and private and path == "study":
                result = scope.study(data["author"], data.get("offset", 0))
            elif write and private and path == "profile":
                result = scope.profile(data["author"])
            elif write and path in ("evidence", "figure"):
                target = (
                    (data["item"], data["parse"], data["page"], data["unit"])
                    if private
                    else scope.resolve(data["ticket"])
                )
                result = scope.evidence(
                    *target, figure=path == "figure", browse=private and data.get("browse") is True
                )
                if path == "figure":
                    return self._send(200, "image/png", result)
            elif not write and private and path == "dashboard":
                result = server.dashboard.read()
            elif private and path.startswith("review/") and server.dashboard.companion:
                if path == "review/decision" and not write:
                    return self.send_error(405)
                return self._send(200, *server.dashboard.companion.request(path[7:], raw))
            else:
                return self.send_error(404)
            self._send(200, *review_http._json(result))
        except LibraryError as exc:
            self.send_error(exc.status if exc.status in (400, 403, 404, 409, 429) else 503)
        except PermissionError:
            self.send_error(403)
        except BlockingIOError:
            self.send_error(429)
        except (KeyError, ValueError, TypeError, RecursionError):
            self.send_error(400)
        except (HTTPException, OSError, RuntimeError):
            self.send_error(503)

    do_GET = do_HEAD = do_POST = _request


class _Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        print("Website request failed", file=sys.stderr)


@contextmanager
def server(private, dashboard, *, public=None, port=0, shelf=None, desk=None, status=None):
    with _Server(("127.0.0.1", port), _Handler) as http:
        http.authority = f"127.0.0.1:{http.server_port}"
        http.prefix = f"/local/{secrets.token_urlsafe(32)}/"
        http.private = private
        http.public = public
        http.dashboard = dashboard
        http.shelf = shelf
        http.desk = desk
        http.status = status
        yield http


def main(args=None):
    parser = argparse.ArgumentParser(prog="fridica-scholar web", description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument(
        "--jobs", type=Path, help="Attach the running review companion for this local profile"
    )
    parser.add_argument("--launcher", type=Path, help="Write the private launch page to this file")
    parser.add_argument(
        "--public-approvals", type=Path, help="Enable / with a separate approved reader account"
    )
    parser.add_argument(
        "--profiles",
        action="store_true",
        help="Show research profile progress in the dashboard, read with SCHOLAR_TOKEN",
    )
    parser.add_argument(
        "--curator",
        action="store_true",
        help="Allow curator decisions from this site, made with SCHOLAR_TOKEN",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--model", help="Local embedding checkpoint")
    group.add_argument(
        "--encoder-command", help="Persistent JSON lines encoder, for example over SSH"
    )
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--dimensions", type=int)
    opts = parser.parse_args(args)
    if not 0 <= opts.port <= 65535:
        parser.error("Invalid port")
    try:
        client = semantic.SemanticLibrary(private=True, timeout=60)
        owner = client.me()
        companion = Companion(opts.jobs) if opts.jobs else None
        encoder = None
        if opts.model:
            encoder = models.load_encoder(
                opts.model, device=opts.device, dimensions=opts.dimensions
            )
        elif opts.encoder_command:
            encoder = PipeEncoder(opts.encoder_command, timeout=240)
        lock = threading.Lock()
        private = Catalogue(client, encoder, lock=lock)
        public = None
        if opts.public_approvals:
            guest = semantic.SemanticLibrary(
                token=os.environ["SCHOLAR_PUBLIC_LIBRARY_TOKEN"], private=True
            )
            if guest.me()["library_id"] == owner["library_id"]:
                parser.error("Provision a separate public library")
            public = Catalogue(guest, encoder, publication=opts.public_approvals, lock=lock)
            public._validate_collection(public._grant())
        trusted = opts.profiles or opts.curator
        curator = Library(token=os.environ["SCHOLAR_TOKEN"], timeout=60) if trusted else None
        dashboard = Dashboard(client, companion, curator)
        desk = web_pages.Desk(curator) if opts.curator else None
        with server(
            private,
            dashboard,
            public=public,
            port=opts.port,
            shelf=web_pages.Shelf(client),
            desk=desk,
            status=web_pages.Status(client, desk, companion, encoder),
        ) as http:
            url = f"http://{http.authority}{http.prefix}"
            if opts.launcher:
                marker = "<!doctype html><!-- Scholar website -->"
                if os.path.lexists(opts.launcher) and not article._read(
                    opts.launcher, 2048
                ).startswith(marker.encode()):
                    parser.error("Choose a different launcher path")
                zotero.write_private(
                    opts.launcher,
                    (
                        marker
                        + f'<meta name="referrer" content="no-referrer"><meta http-equiv="refresh" content="0;url={url}"><a href="{url}">Open Scholar</a>'
                    ).encode(),
                )
            print("Private Scholar website", opts.launcher or url, flush=True)
            if public:
                print(f"Public preview http://{http.authority}/", flush=True)
            try:
                http.serve_forever()
            finally:
                if encoder:
                    encoder.close()
    except KeyboardInterrupt:
        return 0
    except (KeyError, ValueError, OSError, HTTPException, LibraryError, RuntimeError):
        parser.error(
            "Check the Scholar account, encoder, profile, local port and publication grants"
        )
    return 0
