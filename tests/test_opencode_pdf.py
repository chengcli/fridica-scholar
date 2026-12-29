"""Use real page rendering, validation and layered recovery with offline OpenCode events."""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf
from fridica_scholar import article, opencode_pdf, opencode_tools

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/p4/example"


def events(text):
    return [
        {"type": "step_start"},
        {"type": "text", "part": {"text": "Checking the page"}},
        {
            "type": "tool_use",
            "part": {"tool": "scholar_native_text", "state": {"status": "completed"}},
        },
        {"type": "step_finish", "part": {"reason": "tool-calls"}},
        {"type": "step_start"},
        {"type": "text", "part": {"text": text}},
        {"type": "step_finish", "part": {"reason": "stop"}},
    ]


def stream(records):
    return b"\n".join(json.dumps(record).encode() for record in records)


class OpenCodeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = EXAMPLE / "input.pdf"
        self.output = Path(tmp.name) / "result"
        self.blocks = json.loads((EXAMPLE / "out/document.json").read_bytes())["pages"][0]["blocks"]
        self.audit = {
            "verdict": "pass",
            "checked_pages": [1],
            "checked_repairs": [],
            "findings": [],
        }
        article.select_provider("opencode")
        self.addCleanup(article.select_provider, None)

    def test_scoped_tools(self):
        with (
            pymupdf.open(self.source) as pdf,
            patch.object(opencode_tools, "page", pdf[0], create=True),
        ):
            lines = json.loads(opencode_tools.native_text())
            self.assertIn("Cloud cover by latitude", [line[3] for line in lines])
            self.assertTrue(opencode_tools.crop(36, 145, 466, 190).data.startswith(b"\x89PNG"))
            for left in (-1, float("inf"), 470):
                with self.assertRaises(ValueError):
                    opencode_tools.crop(left, 145, 466, 190)

    def test_provider_permission_and_model(self):
        with patch.dict(
            os.environ,
            {"SCHOLAR_PDF_PROVIDER": " OpenCode ", "SCHOLAR_OPENCODE_MODEL": "cloud/test"},
        ):
            self.assertEqual(article.select_provider(None), "opencode")
            self.assertEqual(article.provider_label(), "OpenCode")
            with self.assertRaisesRegex(article.ArticleError, "permission"):
                article.parse_pdf(self.source, self.output)
            with self.assertRaisesRegex(article.ArticleError, "lmstudio"):
                article.parse_pdf(self.source, self.output, allow_provider=True)
        self.assertFalse(self.output.exists())

    def test_multipage_parse_and_audit(self):
        source = self.output.parent / "pair.pdf"
        with pymupdf.open(self.source) as original, pymupdf.open() as pair:
            pair.insert_pdf(original)
            pair.insert_pdf(original)
            pair.save(source)
        roots = []
        model = "lmstudio/test/vision"

        def launch(command, root, timeout, cancel, name, options):
            number = len(roots) % 2 + 1
            self.assertNotIn(root, roots)
            self.assertEqual(
                command[:7], ["opencode", "run", "--standalone", "--format", "json", "-m", model]
            )
            self.assertEqual(command[7:], ["--file", f"{number:04d}.png"])
            self.assertTrue((root / command[-1]).read_bytes().startswith(b"\x89PNG"))
            env = options["env"]
            self.assertNotIn("SCHOLAR_TOKEN", env)
            self.assertEqual(Path(env["HOME"]), root)
            self.assertEqual(env["OPENCODE_DB"], ":memory:")
            config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(config["enabled_providers"], ["lmstudio"])
            self.assertEqual(config["permission"]["*"], "deny")
            self.assertEqual(config["permission"]["scholar_native_text"], "allow")
            tools = config["mcp"]["scholar"]["command"]
            self.assertEqual(tools[-1], str(number))
            self.assertEqual(Path(tools[-2]).read_bytes(), source.read_bytes())
            prompt = (root / name).read_text()
            if number == 2:
                self.assertIn("p1b8", prompt)
            if len(roots) < 2:
                blocks = [dict(b, id=f"p{number}b{i}") for i, b in enumerate(self.blocks, 1)]
                answer = {"blocks": blocks, "issues": []}
            else:
                self.assertIn("independent scientific integrity auditor", prompt)
                self.assertIn(f"physical page {number} only", prompt)
                self.assertIn("Check figures and legends", prompt)
                if number == 1:
                    self.assertIn("p2b1", prompt)
                answer = dict(self.audit, checked_pages=[number])
            roots.append(root)
            options["stdout"].write(stream(events(json.dumps(answer))))
            return True

        with (
            patch.dict(os.environ, {"SCHOLAR_TOKEN": "private", "SCHOLAR_OPENCODE_MODEL": model}),
            patch.object(article, "_launch", side_effect=launch),
        ):
            doc = article.parse_pdf(source, self.output, allow_provider=True)
        self.assertEqual(len(roots), 4)
        self.assertFalse(any(root.exists() for root in roots))
        self.assertEqual(doc, article.validate_bundle(self.output, source=source))
        self.assertEqual(doc["page_count"], 2)
        self.assertIn("scholar_native_text", doc["producer"]["tools"])

    def test_incomplete_audit_stays_partial(self):
        self.audit["checked_pages"] = []
        with (
            patch.object(
                opencode_pdf,
                "_ask",
                side_effect=[{"blocks": self.blocks, "issues": []}, self.audit],
            ),
            self.assertRaisesRegex(article.ArticleError, "Partial article saved"),
        ):
            article.parse_pdf(self.source, self.output, allow_provider=True)
        doc = article.validate_bundle(self.output, source=self.source, allow_partial=True)
        self.assertIn("tool", doc["pages"][0]["issues"])

    def test_section_retry(self):
        self.blocks[2]["issues"] = ["unreadable"]
        self.audit["checked_repairs"] = ["p1b3"]
        repair = {
            "block_id": "p1b3",
            "content_json": json.dumps(self.blocks[2]["content"]),
            "bbox_pt": None,
            "evidence": "Verified visible text in page 1 detail crop",
        }
        with patch.object(
            opencode_pdf,
            "_ask",
            side_effect=[
                {"blocks": self.blocks, "issues": ["unreadable"]},
                {"repairs": []},
                {"repairs": []},
                {"repairs": [repair]},
                self.audit,
            ],
        ) as ask:
            doc = article.parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(doc["pages"][0]["issues"], [])
        self.assertIn("p1b3-detail.png", [p.name for p in ask.call_args_list[3].args[2]])

    def test_one_bounded_retry_for_unstructured_reply(self):
        bad = opencode_pdf._InvalidReply("invalid response")
        with (
            patch.object(opencode_pdf, "_ask", side_effect=[bad, bad]) as ask,
            self.assertRaises(article.ProviderFailure),
        ):
            article.parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(ask.call_args_list[0].args[3], ask.call_args_list[1].args[3])
        self.assertFalse(self.output.exists())

    def test_failed_tool_and_cli_cannot_publish(self):
        with (
            patch.object(article, "_launch", return_value=False),
            self.assertRaises(article.ProviderFailure),
        ):
            article.parse_pdf(self.source, self.output, allow_provider=True)
        self.assertFalse(self.output.exists())
        records = events('{"blocks":[],"issues":[]}')
        records[2]["part"]["state"]["status"] = "error"
        with self.assertRaises(article.ProviderFailure):
            opencode_pdf._answer(io.BytesIO(stream(records)), set())

    def test_stream_integrity(self):
        good = events('```json\n{"ok":true}\n```')
        self.assertEqual(opencode_pdf._answer(io.BytesIO(stream(good)), set()), {"ok": True})
        for bad in (
            good[:-1],
            good[4:],
            good + good,
            events('{"x":1,"x":2}'),
            events("[]"),
            events('{"x":NaN}'),
            good[:2] + [{"type": "tool_use", "part": {"tool": "bash"}}] + good[3:],
            good[:-1] + [{"type": "step_finish", "part": {"reason": "length"}}],
        ):
            with self.assertRaises(article.ProviderFailure):
                opencode_pdf._answer(io.BytesIO(stream(bad)), set())
        with self.assertRaises(article.ProviderUnavailable) as error:
            opencode_pdf._answer(
                io.BytesIO(stream(good + [{"type": "error", "message": "private text"}])), set()
            )
        self.assertNotIn("private text", str(error.exception))
