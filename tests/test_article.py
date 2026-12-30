"""Exercise the article contract with synthetic evidence and offline Codex and Claude doubles."""

import hashlib
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from threading import Event
from unittest.mock import patch

from fridica_scholar import article, layers, sections
from fridica_scholar.article import ArticleError, parse_pdf, validate_bundle

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/p4/example"


class ArticleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = Path(tmp.name) / "job"
        shutil.copytree(EXAMPLE, self.job, ignore=shutil.ignore_patterns(".DS_Store"))
        self.source = self.job / "input.pdf"
        self.output = self.job.parent / "result"
        self.manifest = self.job / "out/document.json"
        self.png = self.job / "out/pages/0001.png"
        self.doc = json.loads(self.manifest.read_bytes())
        self.page = self.doc["pages"][0]
        self.blocks = self.page["blocks"]
        self.passes = []
        self.targets = []
        self.repairs = {}
        self.audit = {}
        self.envelope = {}
        self.model, self.effort = "claude-opus-5-6", "medium"
        self.plant = lambda path: None
        self.addCleanup(article.select_provider, None)

    def save(self, status="complete", data=None):
        data = data if data is not None else json.dumps(self.doc).encode()
        self.manifest.write_bytes(data)
        receipt = {
            "status": status,
            "page_count": self.doc["page_count"],
            "manifest_sha256": hashlib.sha256(data).hexdigest(),
            "errors": ["page"] if status == "partial" else [],
        }
        (self.job / "receipt.json").write_text(json.dumps(receipt))

    def test_golden_bundle(self):
        doc = validate_bundle(self.job, source=self.source, destination=self.output)
        self.assertEqual(doc, self.doc)
        self.assertEqual(validate_bundle(self.output), doc)
        self.assertFalse((self.output / "input.pdf").exists())
        self.assertEqual(self.blocks[5]["content"]["cells"][8]["text"], "0.65")

    def test_finder_metadata_is_ignored_and_never_copied(self):
        for directory in (self.job, self.manifest.parent, self.png.parent):
            (directory / ".DS_Store").write_bytes(b"private Finder metadata")
        doc = validate_bundle(self.job, source=self.source, destination=self.output)
        self.assertEqual(doc, self.doc)
        self.assertEqual(validate_bundle(self.output), doc)
        self.assertEqual(list(self.output.rglob(".DS_Store")), [])
        self.assertEqual(len(list(self.job.rglob(".DS_Store"))), 3)

    def test_finder_lookalikes_links_and_special_files_rejected(self):
        external = self.job.parent / "external"
        external.write_bytes(b"private")
        metadata = self.png.with_name(".DS_Store")
        for kind, create in (
            ("symlink", lambda: metadata.symlink_to(external)),
            ("hard link", lambda: metadata.hardlink_to(external)),
            ("directory", metadata.mkdir),
            ("FIFO", lambda: os.mkfifo(metadata)),
        ):
            with self.subTest(kind=kind):
                create()
                with self.assertRaisesRegex(ArticleError, "Unexpected"):
                    validate_bundle(self.job)
                if kind == "directory":
                    metadata.rmdir()
                else:
                    metadata.unlink()
        metadata.with_name(".DS_Store.bak").touch()
        with self.assertRaisesRegex(ArticleError, "Unexpected"):
            validate_bundle(self.job)

    def test_integrity(self):
        self.source.write_bytes(b"not the selected PDF")
        with self.assertRaisesRegex(ArticleError, "Source PDF digest"):
            validate_bundle(self.job, source=self.source)
        self.manifest.write_bytes(self.manifest.read_bytes() + b"\n")
        with self.assertRaisesRegex(ArticleError, "Manifest digest"):
            validate_bundle(self.job)
        self.save()
        self.png.write_bytes(b"not a PNG")
        with self.assertRaisesRegex(ArticleError, "PNG digest"):
            validate_bundle(self.job)
        self.page["raster"]["sha256"] = hashlib.sha256(self.png.read_bytes()).hexdigest()
        self.save()
        with self.assertRaisesRegex(ArticleError, "Invalid page PNG"):
            validate_bundle(self.job)

    def test_bad_json_and_schema(self):
        for data in (
            b"\xff",
            b'{"a":1,"a":2}',
            b'{"a":NaN}',
            b'{"a":1e999}',
            b'{"a":"\\ud800"}',
            b'{"a":"\\u0000"}',
        ):
            with (
                self.subTest(data=data),
                self.assertRaisesRegex(ArticleError, "Invalid document JSON"),
            ):
                self.save(data=data)
                validate_bundle(self.job)
        self.doc["format"] = "scholar.article/2"
        self.save()
        with self.assertRaisesRegex(ArticleError, "schema"):
            validate_bundle(self.job)

    def test_extra_file_and_links(self):
        extra = self.png.with_name("extra.png")
        extra.write_bytes(b"bad")
        with self.assertRaisesRegex(ArticleError, "Unexpected"):
            validate_bundle(self.job)
        extra.unlink()
        external = self.job.parent / "external"
        self.png.replace(external)
        self.png.symlink_to(external)
        with self.assertRaisesRegex(ArticleError, "link"):
            validate_bundle(self.job)
        self.png.unlink()
        self.png.hardlink_to(external)
        with self.assertRaisesRegex(ArticleError, "regular file"):
            validate_bundle(self.job)

    def test_invalid_blocks_and_pages(self):
        table = self.blocks[5]["content"]
        for target, key, value, error in (
            (self.doc, "page_count", 2, "page count"),
            (self.page, "number", 2, "page order"),
            (self.page, "width_pt", 520, "aspect ratio"),
            (self.page["raster"], "path", "pages/0002.png", "PNG path"),
            (self.page["raster"], "width_px", 100_000, "pixel limit"),
            (self.blocks[0], "id", "p1b2", "block order"),
            (self.blocks[1], "bbox_pt", [0, 0, 1, 600], "bounding box"),
            (self.blocks[3]["content"], "latex", None, "equation"),
            (table, "columns", 4, "Incomplete table"),
            (table["cells"][1], "row_span", 5, "outside table"),
            (table["cells"][0], "column_span", 2, "Overlapping"),
            (table["cells"][2], "text", None, "Unreadable"),
            (self.blocks[1], "continues", "p1b3", "continuation"),
            (self.blocks[4], "continues", "p1b4", "continuation"),
        ):
            with self.subTest(key=key, value=value), patch.dict(target, {key: value}):
                self.save()
                with self.assertRaisesRegex(ArticleError, error):
                    validate_bundle(self.job)
        self.blocks[1]["continues"] = self.blocks[2]["continues"] = "p1b1"
        self.save()
        with self.assertRaisesRegex(ArticleError, "continuation"):
            validate_bundle(self.job)

    def test_partial_requires_review(self):
        self.page.update(state="partial", issues=["math"])
        self.blocks[3]["issues"] = ["math"]
        self.blocks[3]["content"]["latex"] = None
        self.save()
        with self.assertRaisesRegex(ArticleError, "Receipt"):
            validate_bundle(self.job, allow_partial=True)
        self.save("partial")
        with self.assertRaisesRegex(ArticleError, "requires review"):
            validate_bundle(self.job)
        self.assertEqual(validate_bundle(self.job, allow_partial=True), self.doc)
        with (
            patch("fridica_scholar.article.subprocess.run", side_effect=self.codex),
            self.assertRaisesRegex(ArticleError, "saved for review"),
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(validate_bundle(self.output, allow_partial=True), self.doc)

    def codex(self, command, *, cwd, input, env, **kwargs):
        self.assertEqual(command[:2], ["codex", "exec"])
        self.assertEqual(command[command.index("--model") + 1], "gpt-6.3-astra")
        self.assertEqual(command[command.index("--effort") + 1], "medium")
        self.assertEqual(command[command.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(command[command.index("--web-search") + 1], "disabled")
        self.assertIn("--no-subagents", command)
        self.assertIn("--no-read-memories", command)
        self.assertIn("--ignore-user-config", command)
        self.assertTrue(kwargs["check"])
        (prompt,) = cwd.glob("*.md")
        self.passes.append(prompt.name)
        self.assertEqual(input, prompt.read_bytes())
        if prompt.name == "parse-pdf.md":
            self.assertEqual(env.pop("PYTHONDONTWRITEBYTECODE"), "1")
        self.assertTrue(set(env) <= {"PATH", "HOME", "CODEX_HOME"})
        if prompt.name == "classify-margin.md":
            self.assertFalse((cwd / "input.pdf").exists())
        else:
            self.assertEqual((cwd / "input.pdf").read_bytes(), self.source.read_bytes())
        if prompt.name != "parse-pdf.md":
            self.assertEqual(list((cwd / "scratch").iterdir()), [])
        (cwd / "scratch/private").write_text("private")
        result = command[command.index("--output-last-message") + 1]
        schema = command[command.index("--output-schema") + 1]
        self.assertEqual(schema, result.replace(".json", ".schema.json"))
        self.assertTrue((cwd / schema).is_file())
        self.respond(cwd, input, prompt, result)

    def claude(self, command, *, cwd, input, env, stdout, **kwargs):
        self.assertEqual(command[:4], ["claude", "--print", "--output-format", "json"])
        for flag in (
            "--no-session-persistence",
            "--restricted",
            "--safe-mode",
            "--strict-mcp-config",
            "--disable-slash-commands",
        ):
            self.assertIn(flag, command)
        self.assertEqual(command[command.index("--permission-mode") + 1], "dontAsk")
        tools = command[command.index("--tools") + 1]
        self.assertEqual(tools, command[command.index("--allowedTools") + 1])
        self.assertEqual(set(tools.split(",")), {"Bash", "Read", "Write", "Edit", "Glob", "Grep"})
        settings = json.loads(command[command.index("--settings") + 1])
        self.assertEqual(
            settings["sandbox"],
            {
                "enabled": True,
                "autoAllowBashIfSandboxed": True,
                "allowUnsandboxedCommands": False,
                "failIfUnavailable": True,
            },
        )
        self.assertTrue(all(settings["permissions"].values()))
        self.assertEqual(len(settings["permissions"]), 2)
        self.assertTrue(settings["disableClaudeAiConnectors"])
        self.assertEqual(command[command.index("--model") + 1], self.model)
        self.assertEqual(command[command.index("--effort") + 1], self.effort)
        self.assertTrue(kwargs["check"])
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        (prompt,) = cwd.glob("*.md")
        self.passes.append(prompt.name)
        self.assertEqual(input, prompt.read_bytes())
        if prompt.name == "parse-pdf.md":
            self.assertEqual(env.pop("PYTHONDONTWRITEBYTECODE"), "1")
        self.assertTrue(set(env) <= {"PATH", "HOME", "USER", "LOGNAME", "CLAUDE_CONFIG_DIR"})
        self.assertEqual((cwd / "input.pdf").read_bytes(), self.source.read_bytes())
        schema = json.loads(command[command.index("--json-schema") + 1])
        (name,) = (
            p.name for p in cwd.glob("*.schema.json") if json.loads(p.read_bytes()) == schema
        )
        result = name.replace(".schema.json", ".json")
        self.respond(cwd, input, prompt, result)
        # Claude returns the object in its envelope. The CLI also leaves a state folder.
        reply = json.loads((cwd / result).read_bytes())
        (cwd / result).unlink()
        (cwd / ".claude").mkdir()
        (cwd / ".claude/.cc-writes").write_text("state")
        envelope = {"type": "result", "subtype": "success", "is_error": False}
        envelope.update(result=json.dumps(reply), structured_output=reply)
        envelope.update(self.envelope)
        self.plant(cwd / result)
        stdout.write(json.dumps(envelope).encode())

    def respond(self, cwd, input, prompt, result):
        if prompt.name in {"parse-pdf.md", "audit-pdf.md"}:
            self.assertEqual((cwd / "scholar_pdf.py").read_bytes(), article._resource("scholar_pdf.py"))
        elif prompt.name != "classify-margin.md":
            focus = json.loads((cwd / "focus.json").read_bytes())
            targets = json.loads((cwd / "targets.json").read_bytes())
            data = (cwd / "document.json").read_bytes()
            self.assertEqual(focus["manifest_sha256"], hashlib.sha256(data).hexdigest())
            self.assertCountEqual([t["block"]["id"] for t in focus["targets"]], targets)
            for target in focus["targets"]:
                page = json.loads(data)["pages"][target["page"] - 1]
                self.assertIn(target["block"], page["blocks"])
        if prompt.name == "parse-pdf.md":
            self.assertEqual(result, "receipt.json")
            self.assertIn(b"scholar.article/1", input)
            if (cwd / "scratch/draft.json").exists():
                self.assertEqual(list((cwd / "out").iterdir()), [cwd / "out/pages"])
                self.assertTrue((cwd / "scratch/map.txt").is_file())
            else:
                self.assertEqual(list((cwd / "out").iterdir()), [])
            shutil.copytree(self.job / "out", cwd / "out", dirs_exist_ok=True)
            shutil.copyfile(self.job / "receipt.json", cwd / result)
            return
        data = (cwd / "document.json").read_bytes()
        reply = {"manifest_sha256": hashlib.sha256(data).hexdigest()}
        if prompt.name == "audit-pdf.md":
            self.audit_input = input
            self.assertEqual(result, "audit.json")
            self.assertEqual((cwd / "pages/0001.png").read_bytes(), self.png.read_bytes())
            self.changes = json.loads((cwd / "changes.json").read_bytes())
            if (cwd / "sections.json").exists():
                self.audit_crops = json.loads((cwd / "sections.json").read_bytes())["sections"]
                for section in self.audit_crops:
                    self.assertTrue((cwd / section["detail"]["path"]).is_file())
            page = json.loads(data)["pages"][0]
            findings = [{"page": 1, "block_id": None, "issue": i} for i in page["issues"]]
            reply.update(
                verdict="review" if findings else "pass",
                source_sha256=hashlib.sha256(self.source.read_bytes()).hexdigest(),
                checked_pages=[1],
                checked_repairs=list(self.changes),
                cleared=[],
                findings=findings,
            )
            reply.update(self.audit)
        elif prompt.name == "classify-margin.md":
            self.assertEqual(result, "margin.json")
            self.assertEqual([b["id"] for b in json.loads(data)], ["p1b1"])
            self.assertTrue((cwd / "p1b1-context.png").is_file())
            reply.update(exclusions=self.repairs.get(prompt.name, []))
        elif prompt.name == "understand.md":
            self.assertEqual(result, "understanding.json")
            self.assessment_targets = json.loads((cwd / "targets.json").read_bytes())
            self.staged_evidence = json.loads((cwd / "evidence.json").read_bytes())
            self.assertTrue((cwd / "enhance.py").is_file())
            self.assertEqual(self.staged_evidence["source_sha256"], self.doc["source_sha256"])
            reply.update(assessments=self.repairs.get(prompt.name, []))
        else:
            if prompt.name in ("recover-sections.md", "restore-prose.md", "proofread-text.md"):
                self.assertEqual(
                    result,
                    "restoration.json"
                    if prompt.name == "restore-prose.md"
                    else "section-repair.json",
                )
                self.sections = json.loads((cwd / "sections.json").read_bytes())
                self.assertEqual(self.sections["source_sha256"], self.doc["source_sha256"])
                for region in self.sections["sections"]:
                    for label in ("detail", "context"):
                        image = region[label]
                        png = (cwd / image["path"]).read_bytes()
                        self.assertTrue(png.startswith(b"\x89PNG"))
                        self.assertEqual(hashlib.sha256(png).hexdigest(), image["sha256"])
            else:
                self.assertEqual(result, "repair.json")
            self.targets.append(json.loads((cwd / "targets.json").read_bytes()))
            reply.update(repairs=self.repairs.get(prompt.name, []))
        (cwd / result).write_text(json.dumps(reply))

    def test_offline_pdf_helper_seeds_draft_checks_receipt_and_compares_pixels(self):
        with article._stage_pdf(
            self.source, self.output, allow_provider=True, expected_sha256=None
        ) as staged:
            job = staged.job

            def helper(mode, cwd):
                return subprocess.check_output(
                    [sys.executable, "-I", str(job / "scholar_pdf.py"), mode], cwd=cwd
                )

            helper("prepare", job)
            draft = article._document((job / "scratch/draft.json").read_bytes(), "document")
            page = draft["pages"][0]
            self.assertEqual(page["state"], "partial")
            self.assertEqual(page["issues"], ["tool"])
            self.assertTrue(page["blocks"])
            self.assertTrue((job / "scratch/overview-001.png").is_file())
            self.assertFalse((job / "out/document.json").exists())
            self.page["raster"] = page["raster"]
            (job / "out/document.json").write_text(json.dumps(self.doc))
            (job / "receipt.json").write_bytes(helper("finish", job))
            self.assertEqual(validate_bundle(job, source=self.source), self.doc)

            folder = job / "out"
            shutil.copyfile(self.source, folder / "input.pdf")
            (folder / "scratch").mkdir()
            helper("audit", folder)
            checks = json.loads((folder / "scratch/checks.json").read_bytes())
            self.assertTrue(checks[0]["pixels_equal"])
            self.assertIn("p1b6", checks[0]["inspect"])
            self.assertFalse((folder / "audit.json").exists())

    def test_host_prepares_draft_before_extraction_only(self):
        run = subprocess.run

        def extract(command, **kwargs):
            cwd = kwargs["cwd"]
            if (cwd / "parse-pdf.md").exists():
                draft = article._document((cwd / "scratch/draft.json").read_bytes(), "document")
                self.assertEqual(draft["source_sha256"], self.doc["source_sha256"])
                self.assertEqual(draft["pages"][0]["issues"], ["tool"])
                self.assertTrue((cwd / "out/pages/0001.png").exists())
                self.assertFalse((cwd / "out/document.json").exists())
                run(
                    [sys.executable, "-c", "import scholar_pdf"],
                    cwd=cwd, env=kwargs["env"], check=True,
                )
                self.assertFalse((cwd / "__pycache__").exists())
            else:
                self.assertFalse((cwd / "scratch/draft.json").exists())
            self.codex(command, **kwargs)

        with patch.object(subprocess, "run", side_effect=extract):
            parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(self.passes, ["parse-pdf.md", "audit-pdf.md"])

    def test_failed_local_render_leaves_clean_workspace_for_fallback(self):
        def fail(command, work, timeout, cancel, prompt, options):
            self.assertEqual(command[1], "-I")
            self.assertNotEqual(Path(command[2]).parent, work.parent)
            self.assertNotIn("SCHOLAR_TOKEN", options["env"])
            (work / "out/pages").mkdir()
            (work / "scratch/draft.json").write_text("truncated")
            return False

        with (
            article._stage_pdf(
                self.source, self.output, allow_provider=True, expected_sha256=None
            ) as staged,
            patch.object(article, "_launch", side_effect=fail),
        ):
            article._prepare_draft(staged.job, 10, None)
            for name in ("scratch", "out"):
                self.assertFalse(list((staged.job / name).iterdir()))

    def test_column_draft_and_edit_keep_coverage_ids_and_uncertainty(self):
        from fridica_scholar.p4 import scholar_pdf

        blocks = [
            {"id": str(i), "bbox_pt": box, "issues": []}
            for i, box in enumerate([
                [5, 2, 95, 8], [5, 10, 45, 20], [55, 10, 95, 20],
                [5, 21, 45, 30], [55, 21, 95, 30], [5, 32, 95, 40],
            ])
        ]
        ordered = scholar_pdf.reading_order(blocks, 100)
        self.assertEqual([b["id"] for b in ordered], ["0", "1", "3", "2", "4", "5"])
        ordered[3]["continues"] = "3"
        ordered[4]["issues"] = ["math"]
        page = {"blocks": ordered, "number": 1, "issues": [], "state": "ok"}
        with patch.object(scholar_pdf, "MANIFEST", self.manifest):
            scholar_pdf.submit({"pages": [page]})
        saved = json.loads(self.manifest.read_bytes())["pages"][0]
        self.assertEqual(saved["state"], "partial")
        self.assertEqual(saved["issues"], ["math"])
        self.assertEqual(saved["blocks"][3]["continues"], "p1b3")
        self.assertEqual(saved["blocks"][3]["id"], "p1b4")

    def test_draft_helpers_preserve_printed_values_and_require_complete_rows(self):
        from fridica_scholar.p4 import scholar_pdf

        box = [10, 10, 80, 60]
        rows = [["A", "B"], ["0.00", "−3"], ["", None]]
        block = scholar_pdf.table(box, None, rows, header_rows=1)
        self.assertEqual(block["issues"], ["table"])
        cells = block["content"]["cells"]
        self.assertEqual([c["text"] for c in cells], ["A", "B", "0.00", "−3", "", None])
        self.assertEqual([c["role"] for c in cells], ["header"] * 2 + ["data"] * 4)
        article._table(block["content"], block["issues"])
        for invalid in ([["a"], ["1", "2"]], [["a"], [3.0]]):
            with self.assertRaises(ValueError):
                scholar_pdf.table(box, None, invalid, header_rows=1)
        figure = scholar_pdf.figure(box, "Figure 1", ["x", "y"])
        self.assertEqual(figure["bbox_pt"], box)
        self.assertIsNone(figure["content"]["description"])

    def test_native_table_body_preserves_values_and_rejects_ambiguous_layouts(self):
        import pymupdf

        from fridica_scholar.p4 import scholar_pdf

        path = self.job.parent / "grid.pdf"
        with pymupdf.open() as pdf:
            page = pdf.new_page(width=200, height=150)
            for x, y, word in [(90, 60, "1.00"), (20, 40, "03"), (20, 60, "04"), (90, 40, "-2")]:
                page.insert_text((x, y), word, fontsize=10)
            pdf.save(path)
        with patch.object(scholar_pdf, "PDF", path):
            box = [10, 20, 145, 70]
            rows = scholar_pdf.native_rows(1, box, 2, 2)
            self.assertEqual(rows, [["03", "-2"], ["04", "1.00"]])
            for area, columns, count in ((box, 1, 4), (box, 2, 3), ([22, 20, 145, 70], 2, 2)):
                with self.assertRaises(ValueError):
                    scholar_pdf.native_rows(1, area, columns, count)

    def test_unusual_unsigned_exponent_gets_a_crop_without_changing_native_text(self):
        import pymupdf

        from fridica_scholar.p4 import scholar_pdf

        with pymupdf.open() as pdf, patch.object(scholar_pdf, "SCRATCH", self.job):
            page = pdf.new_page()
            page.insert_text((30, 60), "2.05E100")
            checks = []
            scholar_pdf.exponent_checks(page, 1, checks)
            self.assertEqual(checks, [])
            page.insert_text((30, 90), "4.05E+01 2.32E-03 5.21E+02 2.33E+01")
            scholar_pdf.exponent_checks(page, 1, checks)
            self.assertEqual(len(checks), 1)
            self.assertEqual(checks[0]["native"], "2.05E100")
            self.assertTrue((self.job / checks[0]["crop"]).is_file())
            self.assertIn("2.05E100", page.get_text())

    def test_opt_in_usage_reports_only_numeric_counts_and_pass(self):
        def fake(command, **kwargs):
            self.assertIn("--json", command)
            self.assertNotIn("SCHOLAR_PDF_USAGE", kwargs["env"])
            kwargs["stdout"].write(b"x" * 70000 + b"\n")
            event = {"type": "turn.completed", "usage": {
                "input_tokens": 2400, "cached_input_tokens": 900, "output_tokens": 48,
                "paper": "private", "cache_read_input_tokens": "private",
            }}
            kwargs["stdout"].write(json.dumps(event).encode())
            self.codex(command, **kwargs)

        with (
            patch.dict(os.environ, SCHOLAR_PDF_USAGE="1"),
            patch.object(subprocess, "run", side_effect=fake),
            redirect_stderr(io.StringIO()) as output,
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        self.assertNotIn("private", output.getvalue())
        reports = [
            json.loads(line.removeprefix("Scholar PDF usage "))
            for line in output.getvalue().splitlines()
        ]
        self.assertEqual([row["pass"] for row in reports], ["parse-pdf.md", "audit-pdf.md"])
        self.assertEqual(reports[0]["usage"]["cached_input_tokens"], 900)
        self.assertEqual(reports[0]["usage"]["uncached_input_tokens"], 1500)

    def test_usage_mode_preserves_outage_detection(self):
        def fail(command, **kwargs):
            kwargs["stdout"].write(b'{"type":"turn.failed","error":{"message":"quota private"}}')
            raise subprocess.CalledProcessError(1, command)

        with (
            patch.dict(os.environ, SCHOLAR_PDF_USAGE="1"),
            patch.object(subprocess, "run", side_effect=fail),
            redirect_stderr(io.StringIO()) as output,
            self.assertRaises(article.ProviderUnavailable) as caught,
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        self.assertNotIn("private", output.getvalue() + str(caught.exception))

    def test_codex_consent_and_export(self):
        with (
            patch.dict(os.environ, {"SCHOLAR_TOKEN": "private", "AWS_SESSION_TOKEN": "private"}),
            patch("fridica_scholar.article.subprocess.run", side_effect=self.codex) as run,
        ):
            with self.assertRaisesRegex(ArticleError, "permission"):
                parse_pdf(self.source, self.output)
            run.assert_not_called()
            self.assertEqual(parse_pdf(self.source, self.output, allow_provider=True), self.doc)
            with self.assertRaisesRegex(ArticleError, "new bundle"):
                parse_pdf(self.source, self.output, allow_provider=True)
            self.assertEqual(self.passes, ["parse-pdf.md", "audit-pdf.md"])
            self.assertEqual(self.audit_input, article._resource("audit-pdf.md"))
            workspaces = {call.kwargs["cwd"] for call in run.call_args_list}
            self.assertEqual(len(workspaces), 2)
            self.assertFalse(any(p.exists() for p in workspaces))
        self.assertEqual({p.name for p in self.output.iterdir()}, {"receipt.json", "out"})
        self.assertEqual(validate_bundle(self.output, source=self.source), self.doc)

    def test_claude_runs_sandboxed_and_saves_only_the_checked_reply(self):
        self.assertEqual(article.select_provider("claude"), "claude")
        secrets = {"SCHOLAR_TOKEN": "private", "ANTHROPIC_API_KEY": "private", "USER": "reader"}
        with (
            patch.dict(os.environ, secrets),
            patch("fridica_scholar.article.subprocess.run", side_effect=self.claude) as run,
        ):
            with self.assertRaisesRegex(ArticleError, "permission.*Claude"):
                parse_pdf(self.source, self.output)
            run.assert_not_called()
            self.assertEqual(parse_pdf(self.source, self.output, allow_provider=True), self.doc)
            self.assertEqual(self.passes, ["parse-pdf.md", "audit-pdf.md"])
            self.assertEqual(run.call_args.kwargs["env"]["USER"], "reader")
            workspaces = {call.kwargs["cwd"] for call in run.call_args_list}
            self.assertEqual(len(workspaces), 2)
            self.assertFalse(any(p.exists() for p in workspaces))
        self.assertEqual({p.name for p in self.output.iterdir()}, {"receipt.json", "out"})
        self.assertEqual(validate_bundle(self.output, source=self.source), self.doc)

    def test_claude_recovery_layers_match_codex(self):
        article.select_provider("claude")
        self.repairs["recover-text.md"] = [self.damaged_equation()]
        with patch.object(subprocess, "run", side_effect=self.claude):
            parsed = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(self.passes, ["parse-pdf.md", "recover-text.md", "audit-pdf.md"])
        self.assertEqual(self.targets, [["p1b4"]])
        self.assertEqual(list(self.changes), ["p1b4"])
        self.assertEqual(parsed["pages"][0]["state"], "ok")

    def test_claude_failed_or_malformed_reply_is_never_admitted(self):
        article.select_provider("claude")
        for envelope in (
            {"is_error": True},
            {"is_error": None},
            {"structured_output": None},
            {"structured_output": ["complete"]},
        ):
            self.envelope = envelope
            with (
                self.subTest(envelope=envelope),
                patch("fridica_scholar.article.subprocess.run", side_effect=self.claude) as run,
                self.assertRaisesRegex(ArticleError, "Claude PDF extraction failed"),
            ):
                parse_pdf(self.source, self.output, allow_provider=True)
            self.assertFalse(run.call_args.kwargs["cwd"].exists())
            self.assertFalse(self.output.exists())
        for reply in (b"", b"not JSON", b"[]", b'"complete"'):
            with (
                self.subTest(reply=reply),
                patch(
                    "fridica_scholar.article.subprocess.run",
                    side_effect=lambda *a, stdout, reply=reply, **k: stdout.write(reply),
                ),
                self.assertRaisesRegex(ArticleError, "Claude PDF extraction failed"),
            ):
                parse_pdf(self.source, self.output, allow_provider=True)
            self.assertFalse(self.output.exists())
        for exc, error in (
            (subprocess.TimeoutExpired("claude", 1), "Claude PDF extraction timed out"),
            (subprocess.CalledProcessError(1, "claude"), "Claude PDF extraction failed"),
            (FileNotFoundError(), "Could not start the Claude CLI"),
        ):
            with (
                self.subTest(exception=exc),
                patch("fridica_scholar.article.subprocess.run", side_effect=exc),
                self.assertRaisesRegex(ArticleError, error),
            ):
                parse_pdf(self.source, self.output, allow_provider=True)
            self.assertFalse(self.output.exists())

    def test_provider_outage_is_named_and_other_output_stays_unread(self):
        article.select_provider("claude")
        limit = "You've hit your 5-hour limit · resets 11:40am"
        for envelope, error, message in (
            ({"is_error": True, "result": limit}, article.ProviderUnavailable, limit),
            (
                {"is_error": True, "result": "Not logged in · Please run /login\n" + "x" * 300},
                article.ProviderUnavailable,
                "^Claude is unavailable: Not logged in · Please run /login x{166}$",
            ),
            # Only the CLI's own error is read. A reply can quote the article.
            ({"is_error": True, "result": "private text"}, article.ProviderFailure, "failed$"),
            ({"is_error": True, "result": ["usage limit"]}, article.ProviderFailure, "failed$"),
            (
                {"structured_output": None, "result": "private text on a rate limit"},
                article.ProviderFailure,
                "failed$",
            ),
        ):
            self.envelope = envelope
            with (
                self.subTest(envelope=envelope),
                patch("fridica_scholar.article.subprocess.run", side_effect=self.claude),
                self.assertRaisesRegex(error, message),
            ):
                parse_pdf(self.source, self.output, allow_provider=True)
            self.assertFalse(self.output.exists())

        article.select_provider("codex")
        transcript = "user\nprivate text on a usage limit\n"
        for tail, error, message in (
            (
                "ERROR: You\u2019ve hit your usage limit. Try again at Jan 2nd.\n",
                article.ProviderUnavailable,
                "^Codex is unavailable: You\u2019ve hit your usage limit. Try again at Jan 2nd.$",
            ),
            ("ERROR: stream ended early\n", article.ProviderFailure, "^Codex PDF extraction failed$"),
            ("ERROR: usage limit\ncodex\nprivate\n", article.ProviderFailure, "failed$"),
            ("", article.ProviderFailure, "failed$"),
        ):

            def refuse(command, *, stderr, stdout, tail=tail, **kwargs):
                self.assertEqual(stdout, subprocess.DEVNULL)
                stderr.write((transcript * 400 + tail).encode())
                raise subprocess.CalledProcessError(1, "codex")

            with (
                self.subTest(tail=tail),
                patch("fridica_scholar.article.subprocess.run", side_effect=refuse),
                self.assertRaisesRegex(error, message),
            ):
                parse_pdf(self.source, self.output, allow_provider=True)
            self.assertFalse(self.output.exists())

    def test_outage_during_recovery_ends_the_parse_instead_of_saving_a_partial(self):
        outage = article.ProviderUnavailable("Codex is unavailable: usage limit")
        with (
            patch("fridica_scholar.article.subprocess.run", side_effect=self.codex),
            patch.object(layers, "_pass", side_effect=outage),
            self.assertRaises(article.ProviderUnavailable),
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        self.assertFalse(self.output.exists())
        self.repairs["recover-text.md"] = [self.damaged_equation()]
        passes = layers._pass

        def limited(job, doc, data, prompt, *args):
            if prompt == "audit-pdf.md":
                raise outage
            return passes(job, doc, data, prompt, *args)

        with (
            patch("fridica_scholar.article.subprocess.run", side_effect=self.codex),
            patch.object(layers, "_pass", side_effect=limited),
            self.assertRaises(article.ProviderUnavailable),
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        self.assertFalse(self.output.exists())

    def test_claude_reply_never_follows_a_planted_link(self):
        article.select_provider("claude")
        external = self.job.parent / "external"
        external.write_bytes(b"private")
        self.plant = lambda path: path.symlink_to(external)
        with patch("fridica_scholar.article.subprocess.run", side_effect=self.claude):
            self.assertEqual(parse_pdf(self.source, self.output, allow_provider=True), self.doc)
        self.assertEqual(external.read_bytes(), b"private")
        self.plant = lambda path: path.mkdir()
        with (
            patch("fridica_scholar.article.subprocess.run", side_effect=self.claude),
            self.assertRaisesRegex(ArticleError, "Claude PDF extraction failed"),
        ):
            parse_pdf(self.source, self.job.parent / "second", allow_provider=True)
        self.assertFalse((self.job.parent / "second").exists())

    def test_provider_selection(self):
        self.assertEqual(article.select_provider(None), "codex")
        with patch.dict(os.environ, {"SCHOLAR_PDF_PROVIDER": " Claude "}):
            self.assertEqual(article.provider_label(), "Claude")
            self.assertEqual(article.select_provider("codex"), "codex")
            self.assertEqual(article.select_provider(None), "claude")
        for name in ("gemini", "Claude", ""):
            with self.subTest(name=name), self.assertRaisesRegex(ArticleError, "Unknown PDF"):
                article.select_provider(name)
        with (
            patch.dict(os.environ, {"SCHOLAR_PDF_PROVIDER": "gemini"}),
            patch("fridica_scholar.article.subprocess.run") as run,
            self.assertRaisesRegex(ArticleError, "Unknown PDF provider"),
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        run.assert_not_called()
        self.assertEqual(article.provider_label(), "Codex")

    def test_cli_selects_claude_and_its_model(self):
        from fridica_scholar import semantic

        self.model, self.effort = "claude-sonnet-5-6", "high"
        args = ["parse", str(self.source), str(self.output), "--allow-provider"]
        choice = {"SCHOLAR_CLAUDE_MODEL": self.model, "SCHOLAR_CLAUDE_EFFORT": " high "}
        with (
            patch.dict(os.environ, choice),
            patch("fridica_scholar.article.subprocess.run", side_effect=self.claude),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(semantic.main([*args, "--provider", "claude"]), 0)
        self.assertEqual(json.loads(out.getvalue())["page_count"], 1)
        self.assertEqual(self.passes, ["parse-pdf.md", "audit-pdf.md"])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as err:
            semantic.main([*args, "--provider", "gemini"])
        self.assertEqual(err.exception.code, 2)
        article.select_provider("claude")
        for variable, value in (
            ("SCHOLAR_CLAUDE_EFFORT", "extreme"),
            ("SCHOLAR_CLAUDE_MODEL", "--dangerously-skip-permissions"),
        ):
            with (
                self.subTest(variable=variable),
                patch.dict(os.environ, {variable: value}),
                patch("fridica_scholar.article.subprocess.run") as run,
                self.assertRaisesRegex(ArticleError, f"Invalid {variable}"),
            ):
                parse_pdf(self.source, self.job.parent / "invalid", allow_provider=True)
            run.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "requires an executable script")
    def test_batch_claude_reply_larger_than_a_pipe_is_captured(self):
        article.select_provider("claude")
        fake = self.job.parent / "bin/claude"
        fake.parent.mkdir()
        fake.write_text(f"""#!{sys.executable} -I
import json, os, sys
from pathlib import Path
assert sys.stdin.buffer.read() == Path("parse-pdf.md").read_bytes()
assert "SCHOLAR_TOKEN" not in os.environ
os.mkdir(".claude")
reply = {{"status": "complete", "padding": "x" * 300000}}
json.dump({{"is_error": False, "structured_output": reply}}, sys.stdout)
""")
        fake.chmod(0o700)
        with (
            patch.dict(os.environ, PATH=str(fake.parent), SCHOLAR_TOKEN="private"),
            article._stage_pdf(
                self.source, self.output, allow_provider=True, expected_sha256=None
            ) as staged,
        ):
            article._execute(staged.job, 10, cancel=Event())
            reply = json.loads((staged.job / "receipt.json").read_bytes())
            self.assertEqual((reply["status"], len(reply["padding"])), ("complete", 300000))
            self.assertFalse((staged.job / ".claude").exists())
            self.assertEqual(stat.S_IMODE((staged.job / "receipt.json").stat().st_mode), 0o600)

    def repair(self, index):
        block = self.blocks[index]
        return {
            "block_id": block["id"],
            "content_json": json.dumps(block["content"]),
            "evidence": "Visible in the original crop",
        }

    def damaged_equation(self):
        edit = self.repair(3)
        self.page.update(state="partial", issues=["math"])
        self.blocks[3]["issues"] = ["math"]
        self.blocks[3]["content"]["latex"] = None
        self.save("partial")
        return edit

    def test_layers_only_retry_unresolved_blocks_then_audit_all_changes(self):
        self.repairs["recover-text.md"] = [self.damaged_equation()]
        self.repairs["recover-visual.md"] = [self.repair(4)]
        self.page["issues"].append("visual")
        self.blocks[4]["issues"] = ["visual"]
        self.blocks[4]["content"]["labels"][0] = "[unreadable]"
        self.save("partial")
        with patch.object(subprocess, "run", side_effect=self.codex) as run:
            parsed = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(
            self.passes,
            ["parse-pdf.md", "recover-text.md", "recover-visual.md", "audit-pdf.md"],
        )
        self.assertEqual(len({c.kwargs["cwd"] for c in run.call_args_list}), 4)
        self.assertEqual(self.targets, [["p1b4", "p1b5"], ["p1b5"]])
        self.assertEqual(set(self.changes), {"p1b4", "p1b5"})
        self.assertIn(article._resource("audit-repairs.md"), self.audit_input)
        self.assertEqual(parsed["pages"], validate_bundle(EXAMPLE)["pages"])
        self.assertEqual(validate_bundle(self.output, source=self.source), parsed)
        self.assertEqual(validate_bundle(self.job, allow_partial=True), self.doc)

    def test_retry_saved_partial_skips_extraction_and_stops_after_first_recovery(self):
        self.repairs["recover-text.md"] = [self.damaged_equation()]
        old = self.manifest.read_bytes()
        with patch.object(subprocess, "run", side_effect=self.codex) as run:
            with self.assertRaisesRegex(ArticleError, "permission"):
                article.repair_pdf(self.source, self.job, self.output)
            run.assert_not_called()
            parsed = article.repair_pdf(self.source, self.job, self.output, allow_provider=True)
        self.assertEqual(self.passes, ["recover-text.md", "audit-pdf.md"])
        self.assertEqual(self.manifest.read_bytes(), old)
        self.assertEqual(validate_bundle(self.job, allow_partial=True), self.doc)
        self.assertEqual(validate_bundle(self.output, source=self.source), parsed)

    def test_manual_screenshots_follow_exhausted_passes_and_require_audit(self):
        self.repairs["recover-sections.md"] = [dict(self.damaged_equation(), bbox_pt=None)]
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(
            self.passes,
            [
                "parse-pdf.md",
                "recover-text.md",
                "recover-visual.md",
                "recover-sections.md",
                "audit-pdf.md",
            ],
        )
        self.assertEqual(self.targets, [["p1b4"]] * 3)
        (region,) = self.sections["sections"]
        self.assertEqual(
            (region["block_id"], region["page"], region["kind"]), ("p1b4", 1, "equation")
        )
        self.assertEqual(region["bbox_pt"], self.blocks[3]["bbox_pt"])
        self.assertEqual(self.changes["p1b4"]["original_bbox_pt"], region["bbox_pt"])
        fixed = doc["pages"][0]["blocks"][3]
        self.assertEqual(fixed["method"], "manual")
        self.assertEqual(
            fixed["content"], validate_bundle(EXAMPLE)["pages"][0]["blocks"][3]["content"]
        )
        self.assertEqual(validate_bundle(self.output, source=self.source), doc)
        self.assertEqual(list(self.output.rglob("*.png")), [self.output / "out/pages/0001.png"])

    def test_section_only_repair_limits_geometry_edits_to_flagged_regions(self):
        self.page.update(state="partial", issues=["geometry", "visual"])
        self.blocks[5]["issues"] = ["geometry"]
        self.blocks[4]["issues"] = ["visual"]
        self.save("partial")
        targets = ["p1b5", "p1b6"]
        box = [36, 341, 468, 475]
        for index, invalid in ((4, box), (5, None), (5, [6, 1, 5, 5]), (5, [36, 341, 900, 475])):
            with self.subTest(index=index, box=invalid), self.assertRaises(ArticleError):
                layers._propose(
                    self.doc, [dict(self.repair(index), bbox_pt=invalid)], targets, screenshots=True
                )
        self.repairs["recover-sections.md"] = [
            dict(self.repair(4), bbox_pt=None),
            dict(self.repair(5), bbox_pt=box),
        ]
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = article.repair_pdf(
                self.source, self.job, self.output, allow_provider=True, sections_only=True
            )
        self.assertEqual(self.passes, ["recover-sections.md", "audit-pdf.md"])
        self.assertEqual(self.targets, [targets])
        self.assertEqual([r["kind"] for r in self.sections["sections"]], ["figure", "table"])
        self.assertEqual(doc["pages"][0]["blocks"][5]["bbox_pt"], box)
        self.assertEqual(self.audit_crops[0]["bbox_pt"], box)
        self.assertEqual(doc["pages"][0]["blocks"][4]["bbox_pt"], self.blocks[4]["bbox_pt"])
        self.assertEqual(validate_bundle(self.job, allow_partial=True), self.doc)

    def test_displaced_text_is_rendered_again_at_the_corrected_location(self):
        block = self.blocks[2]
        actual = block["bbox_pt"]
        wrong = [0, 0, 10, 10]
        block.update(bbox_pt=wrong, issues=["geometry"])
        self.page.update(state="partial", issues=["geometry"])
        self.save("partial")
        self.repairs["recover-sections.md"] = [dict(self.repair(2), bbox_pt=actual)]
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = article.repair_pdf(
                self.source, self.job, self.output, allow_provider=True, sections_only=True
            )
        self.assertEqual(self.sections["sections"][0]["bbox_pt"], wrong)
        self.assertEqual(self.changes[block["id"]]["original_bbox_pt"], wrong)
        self.assertEqual(self.audit_crops[0]["bbox_pt"], actual)
        self.assertEqual(doc["pages"][0]["blocks"][2]["bbox_pt"], actual)

    def test_auditor_can_confirm_a_flag_already_resolved_by_a_checked_repair(self):
        self.page.update(state="partial", issues=["geometry"])
        self.blocks[2]["issues"] = ["geometry"]
        self.save("partial")
        self.repairs["recover-sections.md"] = [
            dict(self.repair(2), bbox_pt=self.blocks[2]["bbox_pt"])
        ]
        entry = {"block_id": "p1b3", "page": 1, "issue": "geometry", "reason": "Box verified"}
        self.audit = {"cleared": [entry]}
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = article.repair_pdf(
                self.source, self.job, self.output, allow_provider=True, sections_only=True
            )
        self.assertEqual(doc["pages"][0]["issues"], [])
        self.assertNotIn(layers._VERIFIED, doc["producer"]["tools"])
        for invalid in ([entry, entry], [dict(entry, issue="visual")], [dict(entry, block_id=None)]):
            with self.subTest(invalid=invalid), self.assertRaises(ArticleError):
                layers._clear_verified(doc, invalid, self.changes, set())

    def test_repair_confirmation_cannot_clear_another_blocks_issue(self):
        self.page.update(state="partial", issues=["geometry"])
        self.blocks[3]["issues"] = ["geometry"]
        changes = {"p1b3": {"page": 1, "original_issues": ["geometry"]}}
        entry = {"block_id": "p1b3", "page": 1, "issue": "geometry", "reason": "Box verified"}
        layers._clear_verified(self.doc, [entry], changes, set())
        self.assertEqual(self.page["issues"], ["geometry"])
        self.assertEqual(self.blocks[3]["issues"], ["geometry"])
        with self.assertRaises(ArticleError):
            layers._clear_verified(self.doc, [entry], changes, {1})

    def test_audit_restores_original_section_after_rejecting_adjusted_box(self):
        self.page.update(state="partial", issues=["geometry"])
        self.blocks[4]["issues"] = ["geometry"]
        self.save("partial")
        self.repairs["recover-sections.md"] = [dict(self.repair(4), bbox_pt=[36, 207, 468, 319])]
        self.audit = {
            "verdict": "review",
            "findings": [{"page": 1, "block_id": "p1b5", "issue": "geometry"}],
        }
        with (
            patch.object(subprocess, "run", side_effect=self.codex),
            self.assertRaisesRegex(ArticleError, "saved for review"),
        ):
            article.repair_pdf(
                self.source, self.job, self.output, allow_provider=True, sections_only=True
            )
        self.assertEqual(self.passes, ["recover-sections.md", "audit-pdf.md"])
        self.assertIn("p1b5", self.changes)
        self.assertEqual(validate_bundle(self.output, allow_partial=True), self.doc)

    def test_confirmed_geometry_keeps_the_original_box_and_sibling_repair(self):
        self.page.update(state="partial", issues=["geometry", "visual"])
        self.blocks[5]["issues"] = ["geometry"]
        self.blocks[4]["issues"] = ["visual"]
        box = self.blocks[5]["bbox_pt"]
        edits = [dict(self.repair(4), bbox_pt=None), dict(self.repair(5), bbox_pt=box)]
        proposal, _, changes = layers._propose(
            self.doc, edits, ["p1b5", "p1b6"], screenshots=True
        )
        self.assertEqual(set(changes), {"p1b5", "p1b6"})
        self.assertEqual(proposal["pages"][0]["blocks"][5]["bbox_pt"], box)
        self.assertEqual(proposal["pages"][0]["state"], "ok")

    def test_missing_figure_labels_do_not_discard_an_independent_equation(self):
        equation = dict(self.damaged_equation(), bbox_pt=None)
        self.page["issues"].append("visual")
        self.blocks[4]["issues"] = ["visual"]
        missing = dict(self.blocks[4]["content"], labels=[])
        figure = dict(self.repair(4), content_json=json.dumps(missing), bbox_pt=None)
        proposal, _, changes = layers._propose(
            self.doc, [figure, equation], ["p1b4", "p1b5"], screenshots=True
        )
        self.assertEqual(list(changes), ["p1b4"])
        self.assertEqual(proposal["pages"][0]["blocks"][4], self.blocks[4])
        self.assertEqual(proposal["pages"][0]["issues"], ["visual"])
        self.assertEqual(proposal["pages"][0]["state"], "partial")

    def banner(self):
        self.blocks[0]["content"]["text"] = "Publisher logo"
        self.blocks[0]["issues"] = ["visual"]
        self.page.update(state="partial", issues=["visual"])
        self.save("partial")
        self.repairs["classify-margin.md"] = [{"block_id": "p1b1", "reason": "Masthead"}]

    def test_publisher_omission_requires_audit_and_retains_page(self):
        self.banner()
        self.audit.update(verdict="pass", findings=[])
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(self.passes, ["parse-pdf.md", "classify-margin.md", "audit-pdf.md"])
        self.assertEqual(self.changes["p1b1"]["outside_article"], "Masthead")
        self.assertEqual(self.audit_crops[0]["block_id"], "p1b1")
        page = doc["pages"][0]
        self.assertEqual(page["raster"], self.page["raster"])
        self.assertEqual(page["blocks"][0]["content"], self.blocks[1]["content"])
        self.assertEqual(len(page["blocks"]), len(self.blocks) - 1)
        self.assertIn("fridica-scholar/audited-publisher-exclusion", doc["producer"]["tools"])
        self.assertEqual(validate_bundle(self.output, source=self.source), doc)

    def test_cover_thumbnail_with_unreadable_fine_print_can_clear_review(self):
        self.banner()
        cover = self.blocks[0]
        cover["bbox_pt"] = [410, 6, 448, 50]
        cover["content"]["text"] = "ISSN [unreadable]\nEditors\n" + "Journal editor\n" * 26
        cover["issues"].append("unreadable")
        self.page["issues"].append("unreadable")
        self.save("partial")
        self.audit.update(verdict="pass", findings=[])
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(self.passes, ["parse-pdf.md", "classify-margin.md", "audit-pdf.md"])
        page = doc["pages"][0]
        self.assertEqual(page["issues"], [])
        self.assertEqual(page["raster"], self.page["raster"])
        self.assertEqual(
            [b["content"] for b in page["blocks"]], [b["content"] for b in self.blocks[1:]]
        )
        self.assertEqual(validate_bundle(self.output, source=self.source), doc)

    def test_dense_margin_text_requires_a_small_box_above_a_known_title(self):
        from fridica_scholar import regions

        self.banner()
        cover = self.blocks[0]
        cover["content"]["text"] = "Journal editor\n" * 26
        self.assertEqual(regions.targets(self.doc), [])  # Full-width running header.
        cover["bbox_pt"] = [410, 6, 448, 54]
        self.assertEqual(regions.targets(self.doc), [])  # Overlaps the title band.
        cover["bbox_pt"] = [410, 6, 448, 50]
        self.assertEqual(regions.targets(self.doc), ["p1b1"])
        for role in ("author", "paragraph", "footnote", "footer"):
            with patch.dict(cover["content"], role=role):
                self.assertEqual(regions.targets(self.doc), [])
        with patch.dict(self.blocks[1]["content"], role="heading"):
            self.assertEqual(regions.targets(self.doc), [])
        cover["content"]["text"] = "x" * 2049
        self.assertEqual(regions.targets(self.doc), [])

    def test_cover_mark_below_masthead_requires_a_small_box_above_title(self):
        from fridica_scholar import regions

        self.banner()
        mark = self.blocks[0]
        mark["content"].update(role="other", text="IN-89 [unreadable]")
        self.page.update(width_pt=616, height_pt=795)
        self.blocks[1]["bbox_pt"] = [106, 220, 465, 314]
        mark["bbox_pt"] = [454, 84, 542, 187]
        self.assertEqual(regions.targets(self.doc), ["p1b1"])
        with patch.dict(self.page, number=2):
            self.assertEqual(regions.targets(self.doc), [])
        with patch.dict(mark["content"], role="header"):
            self.assertEqual(regions.targets(self.doc), [])
        with patch.dict(self.blocks[1], bbox_pt=[106, 180, 465, 314]):
            self.assertEqual(regions.targets(self.doc), [])
        for box in ([100, 84, 542, 187], [454, 84, 542, 200]):
            with patch.dict(mark, bbox_pt=box):
                self.assertEqual(regions.targets(self.doc), [])

    def test_repeated_publisher_marks_use_small_batches_and_one_audit(self):
        self.banner()
        for i in range(8):
            self.blocks.append(dict(self.blocks[0], id=f"p1b{i + 9}"))
        self.save("partial")
        groups = []

        def respond(job, doc, data, prompt, context, timeout, cancel):
            if prompt == "classify-margin.md":
                groups.append(len(context))
                return {"exclusions": [{"block_id": b, "reason": "Masthead"} for b in context]}
            self.assertEqual(prompt, "audit-pdf.md")
            self.assertEqual(len(context), 9)
            return {
                "verdict": "pass",
                "findings": [],
                "checked_pages": [1],
                "checked_repairs": list(context),
                "source_sha256": doc["source_sha256"],
            }

        with patch.object(layers, "_pass", side_effect=respond) as provider:
            revision = layers.process(self.job, 60, None, resume=True)
        self.assertEqual(groups, [8, 1])
        self.assertEqual(provider.call_count, 3)
        self.assertFalse(revision.partial)
        revision.apply(self.job)
        self.assertEqual(len(validate_bundle(self.job)["pages"][0]["blocks"]), 7)

    def test_disputed_publisher_mark_is_kept(self):
        self.banner()
        self.audit.update(findings=[{"page": 1, "block_id": "p1b1", "issue": "visual"}])
        with patch.object(subprocess, "run", side_effect=self.codex), self.assertRaises(ArticleError):
            parse_pdf(self.source, self.output, allow_provider=True)
        doc = validate_bundle(self.output, allow_partial=True)
        self.assertEqual(doc["pages"][0]["blocks"], self.blocks)
        self.assertNotIn("fridica-scholar/audited-publisher-exclusion", doc["producer"]["tools"])

    def test_margin_check_cannot_drop_article_text_or_evidence(self):
        from fridica_scholar import regions

        self.banner()
        self.blocks[1]["issues"] = ["visual"]
        self.blocks[2]["issues"] = ["visual"]
        self.assertEqual(regions.targets(self.doc), ["p1b1"])
        with self.assertRaises(ArticleError):
            regions.proposed({"exclusions": [{"block_id": "p1b2", "reason": "Logo"}]}, ["p1b1"])
        self.blocks[1]["continues"] = "p1b1"
        self.assertEqual(regions.targets(self.doc), [])
        del self.blocks[1]["continues"]
        self.blocks[4]["attributes"] = [{"sources": ["p1b1"]}]
        self.assertEqual(regions.targets(self.doc), [])

    def missing_prose(self):
        block = self.blocks[2]
        block["content"]["text"] = (
            "Δ depends o[unreadable] liquid depth. It was natur[unreadable] assume this."
        )
        block["issues"] = ["unreadable"]
        self.page.update(state="partial", issues=["unreadable"])
        self.save("partial")
        self.repairs["restore-prose.md"] = [
            {
                "block_id": block["id"],
                "fills": [
                    {"text": "n", "reason": "The verb depends takes the preposition on."},
                    {
                        "text": "al to",
                        "reason": "The phrase natural to assume completes both fragments.",
                    },
                ],
            }
        ]
        return block

    def test_contextual_restore_runs_last_then_requires_independent_audit(self):
        block = self.missing_prose()
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(
            self.passes,
            [
                "parse-pdf.md",
                "recover-text.md",
                "recover-visual.md",
                "recover-sections.md",
                "restore-prose.md",
                "audit-pdf.md",
            ],
        )
        self.assertEqual(self.targets[-1], ["p1b3"])
        self.assertEqual(self.changes["p1b3"]["original"], block["content"])
        self.assertEqual(self.audit_crops[0]["block_id"], "p1b3")
        new = doc["pages"][0]["blocks"][2]
        self.assertEqual(
            new["content"]["text"], "Δ depends on liquid depth. It was natural to assume this."
        )
        self.assertEqual(new["attributes"], self.changes["p1b3"]["restoration"])
        restored = new["content"]["text"]
        for attr in reversed(new["attributes"]):
            offset = int(attr["name"].split(".")[1])
            self.assertEqual(attr["status"], "inferred")
            self.assertEqual(attr["sources"], ["p1b3"])
            self.assertTrue(restored.startswith(attr["value"], offset))
            restored = restored[:offset] + "[unreadable]" + restored[offset + len(attr["value"]) :]
        self.assertEqual(restored, block["content"]["text"])
        self.assertEqual(validate_bundle(self.output, source=self.source), doc)

    def test_contextual_restore_veto_and_missing_coverage_revert_all_fills(self):
        original = self.missing_prose()
        for i, audit in enumerate(
            [
                {
                    "verdict": "review",
                    "findings": [{"page": 1, "block_id": "p1b3", "issue": "unreadable"}],
                },
                {"checked_repairs": []},
                {"checked_pages": []},
            ]
        ):
            self.audit = audit
            out = self.output.with_name(f"attempt-{i}")
            with (
                patch.object(subprocess, "run", side_effect=self.codex),
                self.assertRaisesRegex(ArticleError, "saved for review"),
            ):
                article.repair_pdf(
                    self.source, self.job, out, allow_provider=True, sections_only=True
                )
            self.assertEqual(
                self.passes[-3:], ["recover-sections.md", "restore-prose.md", "audit-pdf.md"]
            )
            self.assertEqual(
                validate_bundle(out, allow_partial=True)["pages"][0]["blocks"][2], original
            )

    def test_contextual_restore_excludes_unsafe_targets_and_insertions(self):
        from fridica_scholar import prose

        block = self.missing_prose()
        for text in (
            "[unreadable]",
            "The total is 4[unreadable] cm.",
            "The value is x = [unreadable] plus more.",
            "An observed value [unreadable][unreadable] is here.",
            "An observed value " + "[unreadable] a " * 5,
        ):
            with patch.dict(block["content"], text=text):
                self.assertFalse(prose.eligible(block))
        for role in ("reference", "title", "author", "header"):
            with patch.dict(block["content"], role=role):
                self.assertFalse(prose.eligible(block))
        with patch.dict(block, issues=["unreadable", "geometry"]):
            self.assertFalse(prose.eligible(block))
        self.assertFalse(prose.eligible(dict(self.blocks[3], issues=["unreadable"])))
        fills = self.repairs["restore-prose.md"][0]["fills"]
        for value in ("", "42", "a" * 25, "a b c d", "=", "−", "[unreadable]", "a\nb"):
            with self.assertRaises(ArticleError):
                prose.restore(block, [dict(fills[0], text=value), fills[1]])
        for invalid in (fills[:1], fills + fills, [dict(fills[0], reason=" "), fills[1]]):
            with self.assertRaises(ArticleError):
                prose.restore(block, invalid)

    def test_contextual_restore_skipped_after_visual_success(self):
        block = self.missing_prose()
        content = dict(
            block["content"], text="Δ depends on liquid depth. It was natural to assume this."
        )
        self.repairs["recover-sections.md"] = [
            {
                "block_id": "p1b3",
                "bbox_pt": None,
                "content_json": json.dumps(content),
                "evidence": "Printed words visible.",
            }
        ]
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = article.repair_pdf(self.source, self.job, self.output, allow_provider=True)
        self.assertNotIn("restore-prose.md", self.passes)
        self.assertNotIn("attributes", doc["pages"][0]["blocks"][2])

    def test_damaged_reference_preserves_surrounding_text_and_scope(self):
        block = self.blocks[2]
        block["content"].update(role="reference", text="Author, 1993. M[unreadable]des. 22.")
        block["issues"] = ["unreadable"]
        self.page.update(state="partial", issues=["unreadable"])
        self.save("partial")
        text = "Author, 1993. M[damaged reference]des. 22."
        edit = self.repair(2)
        edit.update(bbox_pt=None, content_json=json.dumps(dict(block["content"], text=text)))
        for role, issues, new_text, manual in (
            ("paragraph", ["unreadable"], text, True),
            ("reference", ["unreadable", "math"], text, True),
            ("reference", ["unreadable"], text.replace("1993", "1994"), True),
            ("reference", ["unreadable"], text, False),
        ):
            with (
                self.subTest(role=role, issues=issues, text=new_text, manual=manual),
                patch.dict(block["content"], role=role),
                patch.dict(block, issues=issues),
                self.assertRaises(ArticleError),
            ):
                content = dict(block["content"], text=new_text)
                layers._propose(
                    self.doc,
                    [dict(edit, content_json=json.dumps(content))],
                    ["p1b3"],
                    screenshots=manual,
                )
        self.repairs["recover-sections.md"] = [edit]
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = article.repair_pdf(
                self.source, self.job, self.output, allow_provider=True, sections_only=True
            )
        self.assertEqual(self.sections["sections"][0]["role"], "reference")
        self.assertEqual(self.passes, ["recover-sections.md", "audit-pdf.md"])
        self.assertEqual(doc["pages"][0]["blocks"][2]["content"]["text"], text)
        self.assertEqual(self.changes["p1b3"]["original"], block["content"])

    def test_initial_extraction_cannot_award_its_own_bibliography_exception(self):
        block = self.blocks[2]
        block["content"].update(role="reference", text="Author, [damaged reference].")
        block["method"] = "manual"
        self.save()
        with (
            patch.object(subprocess, "run", side_effect=self.codex),
            self.assertRaisesRegex(ArticleError, "saved for review"),
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        result = validate_bundle(self.output, allow_partial=True)
        self.assertEqual(result["pages"][0]["blocks"][2]["issues"], ["unreadable"])

    def test_tampered_screenshot_cannot_clear_a_damaged_equation(self):
        self.repairs["recover-sections.md"] = [dict(self.damaged_equation(), bbox_pt=None)]

        def tamper(*args, **kwargs):
            self.codex(*args, **kwargs)
            if self.passes[-1] == "recover-sections.md":
                path = kwargs["cwd"] / self.sections["sections"][0]["detail"]["path"]
                original = path.read_bytes()
                path.chmod(0o600)
                path.write_bytes(bytes([original[0] ^ 1]) + original[1:])

        with (
            patch.object(subprocess, "run", side_effect=tamper),
            self.assertRaisesRegex(ArticleError, "saved for review"),
        ):
            article.repair_pdf(
                self.source, self.job, self.output, allow_provider=True, sections_only=True
            )
        self.assertEqual(self.passes, ["recover-sections.md", "understand.md", "audit-pdf.md"])
        self.assertEqual(self.changes, {})
        self.assertEqual(validate_bundle(self.output, allow_partial=True), self.doc)

    @staticmethod
    def attribute(name, status="unknown", value=None, *sources):
        return {
            "name": name,
            "status": status,
            "value": value,
            "sources": list(sources),
            "reason": "Checked against the original PDF.",
        }

    def test_audited_figure_attributes_preserve_the_crop_and_evidence(self):
        block = self.blocks[4]
        self.page.update(state="partial", issues=["visual"])
        block["issues"] = ["visual"]
        block["content"]["labels"][1] = "[unreadable]"
        self.save("partial")
        attrs = [
            self.attribute("panel_a.axis", "observed", "North", "p1b5"),
            self.attribute("variable", "contextual", "cloud fraction", "p1b3"),
            self.attribute("label.2"),
        ]
        self.repairs["understand.md"] = [{"block_id": "p1b5", "attributes": attrs}]
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(self.passes[-3:], ["recover-sections.md", "understand.md", "audit-pdf.md"])
        self.assertEqual(self.assessment_targets, ["p1b5"])
        (section,) = self.staged_evidence["sections"]
        self.assertIn("p1b3", [r["block_id"] for r in section["context"]])
        self.assertEqual(section["assets"][0]["dpi"], 600)
        self.assertEqual(self.changes["p1b5"]["original"], block["content"])
        page = doc["pages"][0]
        self.assertEqual(page["raster"], self.page["raster"])
        audited = page["blocks"][4]
        self.assertEqual(audited["attributes"], attrs)
        self.assertEqual(audited["bbox_pt"], block["bbox_pt"])
        self.assertEqual(audited["content"]["labels"], ["North", "Equator", "65%", "South", "45%"])
        self.assertEqual(audited["content"]["caption"], block["content"]["caption"])
        self.assertEqual(validate_bundle(self.output), doc)

    def test_auditor_can_request_an_unknown_only_figure_then_verify_it(self):
        self.blocks[4]["content"].update(caption=None, labels=[], description=None)
        self.save()
        attrs = [self.attribute("interpretation")]
        self.repairs["understand.md"] = [{"block_id": "p1b5", "attributes": attrs}]
        self.audit = {
            "verdict": "review",
            "findings": [{"page": 1, "block_id": "p1b5", "issue": "visual"}],
        }

        def inspect(*args, **kwargs):
            self.codex(*args, **kwargs)
            if self.passes[-1] == "audit-pdf.md":
                self.audit = {}

        with patch.object(subprocess, "run", side_effect=inspect):
            doc = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(
            self.passes,
            ["parse-pdf.md", "audit-pdf.md", "understand.md", "audit-pdf.md"],
        )
        self.assertEqual(self.changes["p1b5"]["attributes"], attrs)
        self.assertEqual(doc["pages"][0]["blocks"][4]["attributes"], attrs)
        self.assertEqual(validate_bundle(self.output), doc)

    def test_inferred_sign_never_becomes_a_transcription(self):
        self.damaged_equation()
        attrs = [
            self.attribute("text", "inferred", "f = -a/b", "p1b4", "p1b3"),
            self.attribute("latex"),
            self.attribute("symbol.minus", "inferred", "-", "p1b3"),
            self.attribute("fragment.lhs", "observed", "f", "p1b4"),
        ]
        self.repairs["understand.md"] = [{"block_id": "p1b4", "attributes": attrs}]
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = article.repair_pdf(self.source, self.job, self.output, allow_provider=True)
        self.assertEqual(validate_bundle(self.output), doc)
        equation = doc["pages"][0]["blocks"][3]
        self.assertEqual(
            equation["content"], dict(self.blocks[3]["content"], text=None, latex=None)
        )
        self.assertEqual(equation["attributes"], attrs)
        self.assertEqual(self.changes["p1b4"]["original"], self.blocks[3]["content"])
        self.assertEqual(validate_bundle(self.job, allow_partial=True), self.doc)

    def test_assessment_does_not_override_audit_or_structural_issues(self):
        self.damaged_equation()
        attrs = [self.attribute("text"), self.attribute("latex")]
        self.repairs["understand.md"] = [{"block_id": "p1b4", "attributes": attrs}]
        self.audit = {
            "verdict": "review",
            "findings": [{"page": 1, "block_id": "p1b4", "issue": "math"}],
        }
        with (
            patch.object(subprocess, "run", side_effect=self.codex),
            self.assertRaisesRegex(ArticleError, "saved for review"),
        ):
            article.repair_pdf(
                self.source,
                self.job,
                self.output,
                allow_provider=True,
                sections_only=True,
            )
        self.assertEqual(self.passes.count("understand.md"), 1)
        self.assertEqual(self.changes["p1b4"]["attributes"], attrs)
        self.assertEqual(validate_bundle(self.output, allow_partial=True), self.doc)
        for issue in ("geometry", "order", "tool", "table", "limit"):
            self.blocks[3]["issues"] = ["math", issue]
            self.assertFalse(layers.uncertainty.targets(self.doc))

    def test_forged_attribute_citations_and_ambiguous_values_are_rejected(self):
        block = self.blocks[4]
        for attrs in (
            [self.attribute("axis", "observed", "N", "p1b3")],
            [self.attribute("axis", "contextual", "N", "p2b2")],
            [self.attribute("axis", "contextual", "N", "p1b1")],
            [self.attribute("axis", "unknown", "N")],
            [self.attribute("axis", "inferred", "N")],
            [self.attribute("axis"), self.attribute("axis")],
            [self.attribute("axis", "observed", "[unreadable]", "p1b5")],
            [self.attribute("axis", "inferred", "North", "p1b3")],
        ):
            with self.subTest(attrs=attrs), self.assertRaises(ArticleError):
                block["attributes"] = attrs
                self.save()
                validate_bundle(self.job)
        block["attributes"] = [self.attribute("axis")]
        self.save()
        with (
            patch.object(subprocess, "run", side_effect=self.codex),
            self.assertRaisesRegex(ArticleError, "first-pass assessment"),
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(self.passes, ["parse-pdf.md"])

    def test_disputed_assessment_can_be_retried_without_losing_a_second_label(self):
        block = self.blocks[4]
        block["content"]["labels"].pop(1)
        old = [self.attribute("label.2"), self.attribute("scale")]
        block.update(attributes=old, issues=["visual"], method="manual")
        self.page.update(state="partial", issues=["visual"])
        self.save("partial")
        attrs = [self.attribute("label.2"), self.attribute("scale", "inferred", "linear", "p1b3")]
        self.repairs["understand.md"] = [{"block_id": "p1b5", "attributes": attrs}]
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = article.repair_pdf(self.source, self.job, self.output, allow_provider=True)
        self.assertEqual(self.passes, ["understand.md", "audit-pdf.md"])
        self.assertEqual(self.changes["p1b5"]["original_attributes"], old)
        audited = doc["pages"][0]["blocks"][4]
        self.assertEqual(audited["content"], block["content"])
        self.assertEqual(audited["attributes"], attrs)
        self.assertEqual(validate_bundle(self.job, allow_partial=True), self.doc)

    def test_unsafe_assessments_do_not_replace_damaged_equation(self):
        self.damaged_equation()
        for attrs in (
            [self.attribute("latex")],
            [
                self.attribute("text"),
                self.attribute("latex"),
                self.attribute("symbol.minus", "inferred", "-", "p9b6"),
            ],
            [self.attribute("text"), self.attribute("latex", "observed", "a", "p1b4")],
            [
                self.attribute("text"),
                self.attribute("latex"),
                self.attribute("symbol.plus", "contextual", "+", "p1b3"),
            ],
        ):
            with (
                self.subTest(attrs=attrs),
                patch.object(
                    layers,
                    "_pass",
                    return_value={"assessments": [{"block_id": "p1b4", "attributes": attrs}]},
                ),
            ):
                doc, _, changes = layers._understand(
                    self.job, self.doc, self.manifest.read_bytes(), ["p1b4"], 10, None
                )
                self.assertEqual(changes, {})
                self.assertEqual(doc, self.doc)

    def test_audit_cannot_keep_a_contextual_claim_after_disputing_its_source(self):
        # A valid assessment on page one cites a paragraph on page two.
        second = json.loads(json.dumps(self.page))
        second.update(number=2, blocks=second["blocks"][2:4])
        second["raster"]["path"] = "pages/0002.png"
        second["blocks"][0]["id"] = "p2b1"
        second["blocks"][1]["id"] = "p2b2"
        self.doc["pages"].append(second)
        self.doc["page_count"] = 2
        self.page.update(state="partial", issues=["visual"])
        self.blocks[4]["issues"] = ["visual"]
        self.save("partial")
        shutil.copyfile(self.png, self.png.with_name("0002.png"))
        attrs = [
            self.attribute("colorbar"),
            self.attribute("variable", "contextual", "cloud fraction", "p2b1"),
        ]
        self.repairs["understand.md"] = [{"block_id": "p1b5", "attributes": attrs}]
        self.audit = {
            "verdict": "review",
            "checked_pages": [1, 2],
            "findings": [
                {"page": 2, "block_id": "p2b1", "issue": "unreadable"},
                {"page": 2, "block_id": "p2b2", "issue": "math"},
            ],
        }
        # Exercise the layer boundary with a synthetic two-page manifest.
        with patch.object(subprocess, "run", side_effect=self.codex):
            result = layers.process(self.job, 10, None, resume=True, sections_only=True)
        self.assertTrue(result.partial)
        self.assertEqual(self.passes.count("understand.md"), 1)
        self.assertIn("p1b5", self.changes)
        reverted = json.loads(result.document)
        self.assertNotIn("attributes", reverted["pages"][0]["blocks"][4])
        self.assertIn("tool", reverted["pages"][0]["issues"])

    def test_tampering_with_context_packet_fails_closed(self):
        self.damaged_equation()
        attrs = [self.attribute("text"), self.attribute("latex")]
        self.repairs["understand.md"] = [{"block_id": "p1b4", "attributes": attrs}]

        def tamper(*args, **kwargs):
            self.codex(*args, **kwargs)
            if self.passes[-1] == "understand.md":
                path = kwargs["cwd"] / "evidence.json"
                path.chmod(0o600)
                path.write_bytes(b"{}")

        with (
            patch.object(subprocess, "run", side_effect=tamper),
            self.assertRaisesRegex(ArticleError, "saved for review"),
        ):
            article.repair_pdf(
                self.source,
                self.job,
                self.output,
                allow_provider=True,
                sections_only=True,
            )
        self.assertEqual(self.changes, {})
        self.assertEqual(validate_bundle(self.output, allow_partial=True), self.doc)

    def test_section_crop_uses_displayed_page_after_rotation(self):
        import io

        import pymupdf
        from PIL import Image

        root = self.job.parent / "crop"
        root.mkdir()
        with pymupdf.open() as pdf:
            pdf.new_page()
            page = pdf.new_page(width=100, height=150)
            page.draw_rect((10, 20, 30, 40), color=None, fill=(1, 0, 0))
            page.set_rotation(90)
            pdf.save(root / "input.pdf")
        block = {
            "id": "p2b1",
            "bbox_pt": [110, 10, 130, 30],
            "content": {"kind": "text", "role": "paragraph"},
        }
        doc = {
            "source_sha256": hashlib.sha256((root / "input.pdf").read_bytes()).hexdigest(),
            "pages": [
                {"blocks": []},
                {"number": 2, "width_pt": 150, "height_pt": 100, "blocks": [block]},
            ],
        }
        staged = {}
        sections.capture(root, doc, ["p2b1"], staged.__setitem__)
        (region,) = json.loads(staged["sections.json"])["sections"]
        self.assertEqual(region["page"], 2)
        self.assertEqual(region["role"], "paragraph")
        self.assertEqual(region["page_size_pt"], [150, 100])
        self.assertEqual(region["context"]["bbox_pt"], [2, 0, 150, 100])
        detail = region["detail"]
        self.assertEqual(detail["bbox_pt"], [104, 4, 136, 36])
        with Image.open(io.BytesIO(staged[detail["path"]])) as image:
            self.assertEqual(image.size, (detail["width_px"], detail["height_px"]))
            self.assertEqual(image.getpixel((image.width // 2, image.height // 2)), (255, 0, 0))

    def test_repair_rejects_nested_output_before_any_provider_call(self):
        self.damaged_equation()
        alias = self.job.parent / "alias"
        alias.symlink_to(self.job, target_is_directory=True)
        with patch.object(subprocess, "run") as run:
            for path in (self.job / "retry", alias / "out/retry"):
                with self.subTest(path=path), self.assertRaisesRegex(ArticleError, "outside"):
                    article.repair_pdf(self.source, self.job, path, allow_provider=True)
                self.assertFalse(path.exists())
            run.assert_not_called()
        self.assertEqual(validate_bundle(self.job, allow_partial=True), self.doc)

    def test_repairs_cannot_erase_labels_captions_or_table_values(self):
        self.page.update(state="partial", issues=["math", "visual", "table"])
        for index, issue in enumerate(self.page["issues"], 3):
            self.blocks[index]["issues"] = [issue]
        self.save("partial")
        cells = self.blocks[5]["content"]["cells"].copy()
        cells[8] = dict(cells[8], text="")
        for i, (index, change) in enumerate(
            (
                (3, {"label": None}),
                (4, {"labels": []}),
                (4, {"caption": None}),
                (5, {"cells": cells}),
            )
        ):
            edit = self.repair(index)
            edit["content_json"] = json.dumps(dict(self.blocks[index]["content"], **change))
            self.repairs["recover-text.md"] = [edit]
            output = self.job.parent / f"lost-evidence-{i}"
            with (
                self.subTest(case=i),
                patch.object(subprocess, "run", side_effect=self.codex),
                self.assertRaisesRegex(ArticleError, "saved for review"),
            ):
                parse_pdf(self.source, output, allow_provider=True)
            self.assertEqual(self.changes, {})
            self.assertEqual(self.targets[-1], ["p1b4", "p1b5", "p1b6"])
            self.assertEqual(validate_bundle(output, allow_partial=True), self.doc)

    def test_invalid_edits_do_not_silently_resolve_issues(self):
        edit = self.damaged_equation()
        for i, edits in enumerate(
            (
                [edit, self.repair(0)],
                [edit, edit],
                [dict(edit, block_id="p1b99")],
                [dict(edit, evidence=" ")],
                [dict(edit, content_json="{")],
                [self.repair(3)],  # Missing LaTeX even though the agent claimed a fix.
            )
        ):
            self.repairs["recover-text.md"] = edits
            output = self.job.parent / f"retry-{i}"
            with (
                self.subTest(case=i),
                patch.object(subprocess, "run", side_effect=self.codex),
                self.assertRaisesRegex(ArticleError, "saved for review"),
            ):
                parse_pdf(self.source, output, allow_provider=True)
            self.assertEqual(self.targets[-2:], [["p1b4"], ["p1b4"]])
            self.assertEqual(self.changes, {})
            self.assertEqual(validate_bundle(output, allow_partial=True), self.doc)

    def test_audit_veto_flags_a_previously_clear_block(self):
        self.audit = {
            "verdict": "review",
            "findings": [{"page": 1, "block_id": "p1b5", "issue": "visual"}],
        }
        with (
            patch.object(subprocess, "run", side_effect=self.codex),
            self.assertRaisesRegex(ArticleError, "saved for review"),
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        with self.assertRaisesRegex(ArticleError, "requires review"):
            validate_bundle(self.output)
        page = validate_bundle(self.output, allow_partial=True)["pages"][0]
        self.assertEqual(page["issues"], ["visual"])
        self.assertEqual(page["blocks"][4]["issues"], ["visual"])

    def test_retry_after_temporary_auditor_failure_only_runs_the_audit(self):
        self.audit = {"manifest_sha256": "0" * 64}
        retry = self.job.parent / "audited"
        with patch.object(subprocess, "run", side_effect=self.codex):
            with self.assertRaisesRegex(ArticleError, "saved for review"):
                parse_pdf(self.source, self.output, allow_provider=True)
            saved = validate_bundle(self.output, allow_partial=True)
            self.assertIn("tool", saved["pages"][0]["issues"])
            self.audit = {}
            self.passes.clear()
            parsed = article.repair_pdf(self.source, self.output, retry, allow_provider=True)
        self.assertEqual(self.passes, ["audit-pdf.md"])
        self.assertEqual(parsed["pages"], self.doc["pages"])
        self.assertEqual(validate_bundle(retry, source=self.source), parsed)
        self.assertEqual(validate_bundle(self.output, allow_partial=True), saved)

    def test_tampering_with_audit_copies_invalidates_an_otherwise_valid_pass(self):
        def tamper(*args, **kwargs):
            self.codex(*args, **kwargs)
            if self.passes[-1] == "audit-pdf.md":
                path = kwargs["cwd"] / name
                data = path.read_bytes()
                path.chmod(0o600)
                path.write_bytes(bytes([data[0] ^ 1]) + data[1:])

        for i, name in enumerate(("input.pdf", "document.json", "changes.json", "pages/0001.png")):
            output = self.job.parent / f"tamper-{i}"
            with (
                self.subTest(name=name),
                patch.object(subprocess, "run", side_effect=tamper),
                self.assertRaisesRegex(ArticleError, "saved for review"),
            ):
                parse_pdf(self.source, output, allow_provider=True)
            page = validate_bundle(output, source=self.source, allow_partial=True)["pages"][0]
            self.assertEqual(page["issues"], ["tool"])
            self.assertEqual(page["blocks"], self.blocks)
        self.assertEqual(validate_bundle(self.job, source=self.source), self.doc)

    def test_auditor_rejecting_a_repair_restores_original_content(self):
        self.repairs["recover-text.md"] = [self.damaged_equation()]
        self.audit = {
            "verdict": "review",
            "findings": [{"page": 1, "block_id": "p1b4", "issue": "math"}],
        }
        with (
            patch.object(subprocess, "run", side_effect=self.codex),
            self.assertRaisesRegex(ArticleError, "saved for review"),
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        self.assertIn("p1b4", self.changes)
        page = validate_bundle(self.output, allow_partial=True)["pages"][0]
        self.assertEqual(page["blocks"], self.blocks)
        self.assertIn("math", page["issues"])

    def test_auditor_cannot_clear_preexisting_page_issues(self):
        self.page.update(state="partial", issues=["order"])
        self.save("partial")
        self.audit = {"verdict": "pass", "findings": []}
        with (
            patch.object(subprocess, "run", side_effect=self.codex),
            self.assertRaisesRegex(ArticleError, "saved for review"),
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(self.passes, ["parse-pdf.md", "audit-pdf.md"])
        page = validate_bundle(self.output, allow_partial=True)["pages"][0]
        self.assertIn("order", page["issues"])
        self.assertEqual(page["state"], "partial")

    def test_proofread_text_and_clear_separate_page_geometry(self):
        block = self.blocks[2]
        block["content"]["text"] = "Radiometry of a Lyrae at 4.78 μm."
        block["issues"] = ["unreadable"]
        self.page.update(state="partial", issues=["unreadable", "geometry"])
        self.save("partial")
        corrected = dict(block["content"], text="Radiometry of α Lyrae at 4.78 μm.")
        self.repairs["proofread-text.md"] = [
            dict(self.repair(2), content_json=json.dumps(corrected), bbox_pt=None)
        ]
        self.audit.update(verdict="pass", findings=[], cleared=[
            {"page": 1, "block_id": None, "issue": "geometry", "reason": "All boxes aligned."}
        ])
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(self.passes[-2:], ["proofread-text.md", "audit-pdf.md"])
        self.assertTrue(self.changes["p1b3"]["proofread"])
        self.assertEqual(len(self.audit_crops), 1)
        self.assertEqual(doc["pages"][0]["blocks"][2]["content"], corrected)
        self.assertEqual(doc["pages"][0]["issues"], [])

    def test_proofreading_cannot_rewrite_measurements_or_reconstruct_gaps(self):
        from fridica_scholar import prose

        b = self.blocks[2]
        b["issues"] = ["unreadable"]
        b["content"]["text"] = "Temperature −2.5 K"
        for text in ("Temperature 2.5 K", "Temperature −2.6 K", "Completely rewritten temperature −2.5 K"):
            with self.subTest(text=text), self.assertRaises(ArticleError):
                prose.check_proofread(b, dict(b["content"], text=text))
        b["content"]["text"] = "Temper[unreadable]ure −2.5 K"
        self.assertFalse(prose.proofreadable(b))

    def test_explicit_page_clearance_preserves_every_block(self):
        self.page.update(state="partial", issues=["order"])
        self.save("partial")
        self.audit = {
            "verdict": "pass", "findings": [],
            "cleared": [{"page": 1, "block_id": None, "issue": "order",
                         "reason": "Caption follows the same plot across the column break."}],
        }
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(doc["pages"][0]["state"], "ok")
        self.assertEqual(doc["pages"][0]["blocks"], self.blocks)
        self.assertIn(layers._VERIFIED, doc["producer"]["tools"])
        self.assertEqual(validate_bundle(self.output, source=self.source), doc)

    def test_layout_clearance_is_bound_to_exact_page_block_and_issue(self):
        self.page.update(state="partial", issues=["geometry"])
        for block in self.blocks[1:3]:
            block["issues"] = ["geometry"]
        first = {"page": 1, "block_id": "p1b2", "issue": "geometry", "reason": "Extra padding"}
        for entries in (
            [first, first], [dict(first, block_id=None)], [dict(first, block_id="p1b4")],
            [dict(first, page=2)], [dict(first, issue="order")], [dict(first, reason=" ")],
        ):
            with self.subTest(entries=entries), self.assertRaises(ArticleError):
                layers._clear_verified(self.doc, entries, {}, set())
        with self.assertRaises(ArticleError):
            layers._clear_verified(self.doc, [first], {}, {1})
        layers._clear_verified(self.doc, [first], {}, set())
        self.assertEqual(self.blocks[1]["issues"], [])
        self.assertEqual(self.blocks[2]["issues"], ["geometry"])
        self.assertEqual(self.page["issues"], ["geometry"])
        self.assertEqual(self.page["state"], "partial")

    def test_layout_clearance_cannot_hide_incomplete_science(self):
        for issue in ("math", "table", "unreadable", "limit", "tool", "visual"):
            self.page.update(state="partial", issues=[issue])
            self.blocks[2]["issues"] = [issue]
            self.blocks[2]["content"]["text"] = "The coefficient is [unreadable]."
            clearance = {"page": 1, "block_id": "p1b3", "issue": issue, "reason": "Padding"}
            with self.subTest(issue=issue), self.assertRaises(ArticleError):
                layers._clear_verified(self.doc, [clearance], {}, set())

    def test_verified_table_requires_complete_grid_and_specific_block(self):
        self.page.update(state="partial", issues=["table"])
        block = self.blocks[5]
        block["issues"] = ["table"]
        entry = {"page": 1, "block_id": block["id"], "issue": "table",
                 "reason": "Every value agrees with the headers and printed row."}
        for ident in (None, self.blocks[4]["id"]):
            with self.subTest(ident=ident), self.assertRaises(ArticleError):
                layers._clear_verified(self.doc, [dict(entry, block_id=ident)], {}, set())
        for value in (None, "[unreadable]"):
            with (
                patch.dict(block["content"]["cells"][4], {"text": value}),
                self.assertRaises(ArticleError),
            ):
                layers._clear_verified(self.doc, [entry], {}, set())
        self.save("partial")
        self.audit.update(verdict="pass", findings=[], cleared=[entry])
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(doc["pages"][0]["state"], "ok")
        self.assertEqual(doc["pages"][0]["blocks"][5]["content"], block["content"])

    def test_sparse_table_changes_need_exact_coordinates_and_independent_audit(self):
        self.page.update(state="partial", issues=["table"])
        block = self.blocks[5]
        block["issues"] = ["table"]
        cell = block["content"]["cells"][8]
        correction = {
            "row": cell["row"], "column": cell["column"], "before": "0.85", "after": "0.65",
        }
        cell["text"] = "0.85"
        self.save("partial")

        def edit(*rows):
            return dict(self.repair(5), bbox_pt=None, content_json=json.dumps({"corrections": rows}))

        for rows in (
            (), (correction, correction), (dict(correction, before="0.2"),),
            (dict(correction, column=999),), (dict(correction, row=True),),
            (dict(correction, after=""),), (dict(correction, after="[unreadable]"),),
        ):
            with self.subTest(rows=rows), self.assertRaises(ArticleError):
                layers._propose(self.doc, [edit(*rows)], ["p1b6"], screenshots=True)
        with self.assertRaises(ArticleError):
            layers._propose(self.doc, [edit(correction)], ["p1b6"])
        self.repairs["recover-sections.md"] = [edit(correction)]
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(self.changes["p1b6"]["original"], block["content"])
        self.assertEqual(self.audit_crops[0]["block_id"], "p1b6")
        self.assertTrue(self.audit_crops[0]["technical"])
        self.assertEqual(doc["pages"][0]["blocks"][5]["content"]["cells"][8]["text"], "0.65")
        self.assertEqual(cell["text"], "0.85")

    def test_verified_copy_still_requires_evidence_complete_content_and_audit(self):
        self.page.update(state="partial", issues=["table"])
        block = self.blocks[5]
        block["issues"] = ["table"]
        self.save("partial")
        edit = dict(self.repair(5), content_json="=")
        proposed, _, changes = layers._propose(self.doc, [edit], ["p1b6"])
        self.assertEqual(proposed["pages"][0]["blocks"][5]["content"], block["content"])
        self.assertEqual(changes["p1b6"]["original"], block["content"])
        with patch.dict(block["content"]["cells"][0], text=None), self.assertRaises(ArticleError):
            layers._propose(self.doc, [edit], ["p1b6"])
        with patch.dict(edit, evidence=""), self.assertRaises(ArticleError):
            layers._propose(self.doc, [edit], ["p1b6"])
        self.repairs["recover-text.md"] = [edit]
        self.audit.update(
            verdict="review", findings=[{"page": 1, "block_id": "p1b6", "issue": "table"}]
        )
        with (
            patch.object(subprocess, "run", side_effect=self.codex),
            self.assertRaisesRegex(ArticleError, "Partial article"),
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        self.assertIn("p1b6", self.changes)
        doc = validate_bundle(self.output, allow_partial=True)
        self.assertIn("table", doc["pages"][0]["issues"])

    def test_trimming_duplicate_prose_requires_exact_following_blocks_and_audit(self):
        self.page.update(state="partial", issues=["table"])
        block = self.blocks[5]
        block["issues"] = ["table"]
        table = block["content"]
        paragraph = self.blocks[6]["content"]
        paragraph["text"] = "The cloud fraction is measured for each latitude band. " * 4
        table["rows"] = 5
        table["cells"].append({
            "row": 5, "column": 1, "column_span": 3, "role": "data", "text": paragraph["text"],
        })
        self.save("partial")
        edit = dict(self.repair(5), content_json='{"trim_after_row":4}', bbox_pt=None)
        with self.assertRaises(ArticleError):
            layers._propose(self.doc, [edit], ["p1b6"])
        with patch.dict(paragraph, text="Unrelated text"), self.assertRaises(ArticleError):
            layers._propose(self.doc, [edit], ["p1b6"], screenshots=True)
        with (
            patch.dict(table["cells"][-1], text=paragraph["text"] + " −1"),
            self.assertRaises(ArticleError),
        ):
            layers._propose(self.doc, [edit], ["p1b6"], screenshots=True)
        self.repairs["recover-sections.md"] = [edit]
        self.audit.update(
            verdict="review", findings=[{"page": 1, "block_id": "p1b6", "issue": "table"}]
        )
        with patch.object(subprocess, "run", side_effect=self.codex), self.assertRaises(ArticleError):
            parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(self.changes["p1b6"]["table_operation"], {"trim_after_row": 4})
        saved = validate_bundle(self.output, allow_partial=True)
        self.assertEqual(saved["pages"][0]["blocks"][5], block)

    def test_adjacent_pairs_are_derived_from_printed_values_only(self):
        self.page.update(state="partial", issues=["table"])
        block = self.blocks[5]
        block["issues"] = ["table"]
        cells = block["content"]["cells"]
        cells[3].update(text="−7\n−20\n−27\n−33", role="data", row_span=3)
        del cells[9], cells[6]
        edit = dict(self.repair(5), content_json='{"paired_column":1}', bbox_pt=None)
        proposed, _, _ = layers._propose(self.doc, [edit], ["p1b6"], screenshots=True)
        result = proposed["pages"][0]["blocks"][5]["content"]["cells"]
        self.assertEqual([c["text"] for c in result[3::3]], ["−7, −20", "−20, −27", "−27, −33"])
        self.assertEqual([c for c in result if c["column"] > 1],
                         [c for c in cells if c["column"] > 1])
        for invalid in ("1\n2\n3", "1\n2\n3\n?", "1\n2\n3\n4\n5"):
            with patch.dict(cells[3], text=invalid), self.assertRaises(ArticleError):
                layers._propose(self.doc, [edit], ["p1b6"], screenshots=True)

    def test_equation_gets_independent_high_resolution_crop_after_text_repair(self):
        self.repairs["recover-text.md"] = [self.damaged_equation()]
        with patch.object(subprocess, "run", side_effect=self.codex):
            parse_pdf(self.source, self.output, allow_provider=True)
        region, = self.audit_crops
        self.assertEqual(region["block_id"], "p1b4")
        detail = region["detail"]
        left, _, right, _ = detail["bbox_pt"]
        self.assertAlmostEqual(detail["width_px"], min(3600, (right - left) * 600 / 72), delta=2)

    def test_table_realignment_requires_screenshot_and_preserves_values(self):
        self.page.update(state="partial", issues=["table"])
        table = self.blocks[5]
        table["issues"] = ["table"]
        cells = table["content"]["cells"]
        cells[10]["text"] = ""
        edit = dict(self.repair(5), bbox_pt=None)
        moved = json.loads(edit["content_json"])
        moved["cells"][10]["text"], moved["cells"][7]["text"] = "65", ""
        edit["content_json"] = json.dumps(moved)
        with self.assertRaises(ArticleError):
            layers._propose(self.doc, [edit], ["p1b6"])
        proposed, _, changes = layers._propose(self.doc, [edit], ["p1b6"], screenshots=True)
        self.assertEqual(proposed["pages"][0]["blocks"][5]["content"], moved)
        self.assertEqual(changes["p1b6"]["original"], table["content"])
        for index, text in [(10, "56"), (8, ""), (0, "Incorrect")]:
            with patch.dict(moved["cells"][index], {"text": text}):
                edit["content_json"] = json.dumps(moved)
                with self.assertRaises(ArticleError):
                    layers._propose(self.doc, [edit], ["p1b6"], screenshots=True)

    def test_figure_cover_requires_classification_before_omission(self):
        from fridica_scholar import regions

        self.banner()
        self.blocks[0].update(
            bbox_pt=[410, 6, 448, 50],
            content={"kind": "figure", "labels": ["ISSN [unreadable]"],
                     "caption": None, "description": None},
        )
        self.blocks[0]["issues"].append("unreadable")
        self.page["issues"].append("unreadable")
        self.save("partial")
        for field in ("caption", "description"):
            with patch.dict(self.blocks[0]["content"], {field: "Figure 1"}):
                self.assertEqual(regions.targets(self.doc), [])
        self.audit.update(verdict="pass", findings=[])
        with patch.object(subprocess, "run", side_effect=self.codex):
            doc = parse_pdf(self.source, self.output, allow_provider=True)
        self.assertEqual(self.passes, ["parse-pdf.md", "classify-margin.md", "audit-pdf.md"])
        self.assertIn(regions.OMITTED, doc["producer"]["tools"])
        self.assertEqual(doc["pages"][0]["raster"], self.page["raster"])

    def test_incomplete_or_invalid_audit_discards_proposed_repairs(self):
        self.repairs["recover-text.md"] = [self.damaged_equation()]
        for i, audit in enumerate(
            (
                {"checked_pages": []},
                {"checked_pages": [1, 1]},
                {"checked_repairs": []},
                {"manifest_sha256": "0" * 64},
                {"source_sha256": "0" * 64},
                {"verdict": "review", "findings": []},
                {"unexpected": "invalid schema"},
            )
        ):
            self.audit = audit
            output = self.job.parent / f"failed-audit-{i}"
            with (
                self.subTest(audit=audit),
                patch.object(subprocess, "run", side_effect=self.codex),
                self.assertRaisesRegex(ArticleError, "saved for review"),
            ):
                parse_pdf(self.source, output, allow_provider=True)
            page = validate_bundle(output, allow_partial=True)["pages"][0]
            self.assertEqual(page["blocks"], self.blocks)
            self.assertIn("tool", page["issues"])

    def test_optional_dependencies_checked_before_provider(self):
        for dependency in ("jsonschema", "PIL", "pymupdf"):
            with (
                self.subTest(dependency=dependency),
                patch.dict(sys.modules, {dependency: None}),
                patch("fridica_scholar.article.subprocess.run") as run,
            ):
                with self.assertRaisesRegex(ArticleError, r"fridica-scholar\[pdf\]"):
                    parse_pdf(self.source, self.output, allow_provider=True)
                run.assert_not_called()

    def test_codex_failure_and_cleanup(self):
        for exc in (
            subprocess.TimeoutExpired("codex", 1),
            subprocess.CalledProcessError(1, "codex"),
        ):
            with (
                self.subTest(exception=exc),
                patch("fridica_scholar.article.subprocess.run", side_effect=exc) as run,
                self.assertRaises(ArticleError),
            ):
                parse_pdf(self.source, self.output, allow_provider=True)
            self.assertFalse(run.call_args.kwargs["cwd"].exists())
            self.assertFalse(self.output.exists())

    def test_changed_source(self):
        def replace_source(*args, **kwargs):
            self.codex(*args, **kwargs)
            self.source.replace(self.job.parent / "former")
            shutil.copyfile(EXAMPLE / "input.pdf", self.source)

        with (
            patch("fridica_scholar.article.subprocess.run", side_effect=replace_source),
            self.assertRaisesRegex(ArticleError, "changed"),
        ):
            parse_pdf(self.source, self.output, allow_provider=True)
        self.assertFalse(self.output.exists())

    def test_cancelled_batch_never_starts_codex(self):
        cancel = Event()
        cancel.set()
        with (
            patch.object(subprocess, "Popen") as start,
            self.assertRaisesRegex(ArticleError, "cancelled"),
        ):
            article._run_provider(self.job, 1800, cancel=cancel)
        start.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_batch_timeout_stops_provider_group(self):
        with (
            article._stage_pdf(
                self.source, self.output, allow_provider=True, expected_sha256=None
            ) as staged,
            patch.object(subprocess, "Popen") as launch,
            patch.object(os, "killpg") as kill,
        ):
            process = launch.return_value.__enter__.return_value
            process.poll.return_value = None
            with self.assertRaisesRegex(ArticleError, "timed out"):
                article._run_provider(staged.job, 0, cancel=Event())
            self.assertTrue(launch.call_args.kwargs["start_new_session"])
            kill.assert_called_once_with(process.pid, signal.SIGKILL)
        self.assertFalse(staged.job.exists())
        self.assertFalse(self.output.exists())

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_batch_cancellation_reaps_codex_and_stops_its_tool(self):
        import fcntl

        # Both processes hold the same lock until they exit. This also works on
        # systems where an exited, orphaned child is not immediately reaped.
        fake = self.job.parent / "codex"
        fake.write_text(f"""#!{sys.executable} -I
import fcntl, os, sys, time
from pathlib import Path
assert sys.stdin.buffer.read() == Path("parse-pdf.md").read_bytes()
lock = open("running", "w")
fcntl.flock(lock, fcntl.LOCK_EX)
if os.fork() == 0:
    Path("pid").write_text(str(os.getppid()))
    Path("pid").rename("ready")
    time.sleep(15)
    os._exit(0)
os.wait()
""")
        fake.chmod(0o700)
        cancel = Event()
        with (
            patch.dict(os.environ, PATH=str(fake.parent)),
            article._stage_pdf(
                self.source, self.output, allow_provider=True, expected_sha256=None
            ) as staged,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            ready = staged.job / "ready"
            future = pool.submit(article._run_provider, staged.job, 10, cancel=cancel)
            deadline = time.monotonic() + 5
            try:
                while not ready.exists() and not future.done() and time.monotonic() < deadline:
                    time.sleep(0.01)
            finally:
                cancel.set()
            with self.assertRaisesRegex(ArticleError, "cancelled"):
                future.result(timeout=2)
            with self.assertRaises(ChildProcessError):
                os.waitpid(int(ready.read_text()), os.WNOHANG)
            with (staged.job / "running").open("r+") as lock:
                deadline = time.monotonic() + 2
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            self.fail("Codex tool still running after cancellation")
                        time.sleep(0.01)
        self.assertFalse(staged.job.exists())
        self.assertFalse(self.output.exists())

    def test_failed_receipt_never_admitted(self):
        receipt = {
            "status": "failed",
            "page_count": 0,
            "errors": ["tool"],
            "manifest_sha256": None,
        }
        (self.job / "receipt.json").write_text(json.dumps(receipt))
        self.manifest.unlink()
        with self.assertRaisesRegex(ArticleError, "reported failure"):
            validate_bundle(self.job, allow_partial=True)
