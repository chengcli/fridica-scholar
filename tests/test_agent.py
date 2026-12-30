"""Exercise the installed Scholar MCP executable against a loopback HTTP fixture."""

import json
import subprocess
import sys
import unittest
from contextlib import asynccontextmanager
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

COMMAND = str(Path(sys.executable).with_name("fridica-scholar-mcp"))
AGENT, READER, CURATOR = "agent" * 6, "reader" * 6, "curator" * 6
PAPER, AUTHOR = str(uuid4()), str(uuid4())
PROPOSAL = {"paper_id": PAPER, "author_id": AUTHOR, "evidence": "Matching ORCID on page 1"}
SOURCE = {"author_id": AUTHOR, "kind": "thesis", "url": "https://repository.example.edu/1"}


@asynccontextmanager
async def session(url, token, *args, **env):
    params = StdioServerParameters(
        command=COMMAND,
        args=list(args),
        env={"SCHOLAR_URL": url, "SCHOLAR_AGENT_TOKEN": token, **env},
    )
    async with (
        stdio_client(params) as streams,
        ClientSession(*streams, read_timeout_seconds=timedelta(seconds=20)) as client,
    ):
        await client.initialize()
        yield client


class Handler(BaseHTTPRequestHandler):
    def respond(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls.append(
            (
                self.command,
                self.path,
                self.headers["Authorization"],
                json.loads(body) if body else None,
            )
        )
        status, data = self.server.reply
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    do_GET = do_POST = do_PUT = respond

    def log_message(self, *args):
        pass


class AgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.http = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        self.http.calls = []
        self.http.reply = 403, {"error": CURATOR}
        thread = Thread(target=self.http.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.http.shutdown)

    def test_startup_requires_explicit_separate_credentials(self):
        env = {"SCHOLAR_URL": self.url, "SCHOLAR_TOKEN": CURATOR}
        for args, extra in [
            ([], {}),
            (["--semantic"], {"SCHOLAR_AGENT_TOKEN": AGENT}),
            (["--semantic"], {"SCHOLAR_AGENT_TOKEN": AGENT, "SCHOLAR_CONTENT_TOKEN": AGENT}),
            ([], {"SCHOLAR_AGENT_TOKEN": AGENT, "SCHOLAR_URL": "http://example.org"}),
        ]:
            with self.subTest(args=args, keys=extra.keys()):
                result = subprocess.run(
                    [COMMAND, *args],
                    check=False,
                    input="",
                    env=env | extra,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                for secret in (CURATOR, AGENT):
                    self.assertNotIn(secret, result.stderr)

    async def test_default_is_read_only_even_with_other_tokens(self):
        async with session(
            self.url, AGENT, SCHOLAR_TOKEN=CURATOR, SCHOLAR_CONTENT_TOKEN=READER
        ) as c:
            tools = (await c.list_tools()).tools
            self.assertEqual(
                {tool.name for tool in tools},
                {
                    "scholar_" + name
                    for name in (
                        "search",
                        "authors",
                        "paper",
                        "trajectory",
                        "suggestions",
                        "history",
                        "profile",
                        "lineage",
                    )
                },
            )
            self.assertTrue(all(t.annotations.readOnlyHint for t in tools))
            for name, args in [
                ("propose_authorship", PROPOSAL),
                ("propose_profile_source", SOURCE),
                ("lineage", {"author_id": AUTHOR, "depth": 5}),
                ("profile", {"author_id": "../papers"}),
                ("profile", {"author_id": AUTHOR, "evidence": True}),
                ("semantic_search", {"query": "water"}),
                ("search", {"url": self.url}),
                ("search", {"limit": True}),
                ("search", {"limit": 1.25}),
                ("search", {"limit": 51}),
                ("search", {"year_from": 2025, "year_to": 2024}),
                ("search", {"author_ids": ["invalid"]}),
                ("paper", {"paper_id": "../authors"}),
            ]:
                self.assertTrue((await c.call_tool("scholar_" + name, args)).isError)
            self.assertEqual(self.http.calls, [])
            result = await c.call_tool("scholar_paper", {"paper_id": PAPER})
            self.assertTrue(result.isError)
            self.assertIn("403", result.content[0].text)
            self.assertNotIn(CURATOR, result.model_dump_json())
            self.http.reply = 200, [{"id": PAPER}, {"id": str(uuid4())}]
            result = await c.call_tool("scholar_search", {"limit": 1.0, "offset": 3.0, "tag": "A"})
            self.assertIs(type(self.http.calls[-1][-1]["limit"]), int)
            self.assertEqual(
                result.structuredContent, {"papers": [{"id": PAPER}], "next_offset": 4}
            )
            self.assertEqual(json.loads(result.content[0].text), result.structuredContent)
            self.assertEqual(
                self.http.calls,
                [
                    ("GET", f"/v1/papers/{PAPER}", "Bearer " + AGENT, None),
                    (
                        "POST",
                        "/v1/papers/query",
                        "Bearer " + AGENT,
                        {"limit": 2, "offset": 3, "tag": "A"},
                    ),
                ],
            )
            self.http.reply = 200, {"lineage": {"mentors": [], "trainees": []}}
            result = await c.call_tool("scholar_profile", {"author_id": AUTHOR})
            self.assertEqual(result.structuredContent, self.http.reply[1])
            await c.call_tool("scholar_lineage", {"author_id": AUTHOR, "depth": 3.0})
            await c.call_tool("scholar_lineage", {"author_id": AUTHOR})
            self.assertEqual(
                [call[1] for call in self.http.calls[2:]],
                [
                    f"/v1/authors/{AUTHOR}/profile",
                    f"/v1/authors/{AUTHOR}/lineage?depth=3",
                    f"/v1/authors/{AUTHOR}/lineage?depth=2",
                ],
            )
            self.http.reply = 200, {"title": "x" * (256 * 1024)}
            oversized = await c.call_tool("scholar_paper", {"paper_id": PAPER})
            self.assertTrue(oversized.isError)
            self.assertIn("too large", oversized.content[0].text)

    async def test_only_host_options_select_the_local_encoder(self):
        self.http.reply = 200, {"results": [], "fallback": None}
        async with session(
            self.url,
            AGENT,
            "--semantic",
            "--model",
            "baseline",
            "--dimensions",
            "64",
            "--reranker",
            "baseline",
            SCHOLAR_CONTENT_TOKEN=READER,
        ) as client:
            result = await client.call_tool("scholar_semantic_search", {"query": "Jupiter"})
            self.assertFalse(result.isError)
            self.assertIsNone(result.structuredContent["fallback"])
            (request,) = self.http.calls
            self.assertEqual(request[:3], ("POST", "/v1/search/semantic", "Bearer " + READER))
            body = request[3]
            self.assertTrue(body["rerank"])
            self.assertEqual(body["profile"]["model"], "baseline")
            self.assertEqual(len(body["vector"]), 64)

    async def test_proposal_and_semantic_tools_are_narrow_and_use_distinct_tokens(self):
        async with session(
            self.url,
            AGENT,
            "--allow-suggestions",
            "--semantic",
            SCHOLAR_CONTENT_TOKEN=READER,
        ) as c:
            tools = {tool.name: tool for tool in (await c.list_tools()).tools}
            propose, semantic = "scholar_propose_authorship", "scholar_semantic_search"
            self.assertFalse(tools[propose].annotations.readOnlyHint)
            self.assertTrue(tools[semantic].annotations.readOnlyHint)
            for override in (
                {"status": "confirmed"},
                {"expected_revision": 1},
                {"token": CURATOR},
                {"evidence": "   "},
                {"evidence": "é" * 4097},
                {"evidence": "A\0B"},
            ):
                result = await c.call_tool(propose, PROPOSAL | override)
                self.assertTrue(result.isError)
                self.assertNotIn(CURATOR, result.model_dump_json())
            source = "scholar_propose_profile_source"
            self.assertFalse(tools[source].annotations.readOnlyHint)
            for override in (
                {"kind": "linkedin"},
                {"url": "file:///etc/passwd"},
                {"binding": "curator"},
                {"author_id": "me"},
            ):
                self.assertTrue((await c.call_tool(source, SOURCE | override)).isError)
            for override in (
                {"encoder": "/tmp"},
                {"filters": {"url": self.url}},
                {"token": READER},
            ):
                self.assertTrue((await c.call_tool(semantic, {"query": "ice", **override})).isError)
            self.assertEqual(self.http.calls, [])
            self.http.reply = 200, {"id": AUTHOR, "status": "suggested", "revision": 1}
            self.assertFalse((await c.call_tool(propose, PROPOSAL)).isError)
            self.http.reply = 200, {"results": []}
            result = await c.call_tool(
                semantic, {"query": "ice", "filters": {"tag": "A", "year_from": 2020.0}}
            )
            self.assertIs(type(self.http.calls[-1][-1]["filters"]["year_from"]), int)
            self.assertEqual(result.structuredContent["fallback"], "encoder_unavailable")
            self.assertEqual(
                self.http.calls,
                [
                    (
                        "PUT",
                        f"/v1/papers/{PAPER}/authors/{AUTHOR}",
                        "Bearer " + AGENT,
                        {
                            "status": "suggested",
                            "expected_revision": 0,
                            "evidence": PROPOSAL["evidence"],
                        },
                    ),
                    (
                        "POST",
                        "/v1/search/semantic",
                        "Bearer " + READER,
                        {
                            "query": "ice",
                            "filters": {"tag": "A", "year_from": 2020},
                            "style": False,
                            "limit": 10,
                        },
                    ),
                ],
            )
            self.http.reply = 200, {"id": str(uuid4()), "binding": "unbound"}
            proposed = await c.call_tool(source, SOURCE)
            self.assertEqual(proposed.structuredContent["binding"], "unbound")
            self.assertEqual(
                self.http.calls[-1],
                (
                    "POST",
                    f"/v1/authors/{AUTHOR}/profile-sources",
                    "Bearer " + AGENT,
                    {"kind": "thesis", "locator": SOURCE["url"]},
                ),
            )
