"""Exercise the article contract with synthetic evidence and an offline Codex double."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from fridica_scholar import article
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
        self.assertEqual(command[command.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(command[command.index("--web-search") + 1], "disabled")
        self.assertIn("--no-subagents", command)
        self.assertIn("--no-read-memories", command)
        self.assertIn("--ignore-user-config", command)
        self.assertTrue(kwargs["check"])
        self.assertEqual(input, (cwd / "parse-pdf.md").read_bytes())
        self.assertIn(b"scholar.article/1", input)
        self.assertTrue(set(env) <= {"PATH", "HOME", "CODEX_HOME"})
        self.assertEqual((cwd / "input.pdf").read_bytes(), self.source.read_bytes())
        self.assertEqual(list((cwd / "out").iterdir()), [])
        self.assertEqual(list((cwd / "scratch").iterdir()), [])
        (cwd / "scratch/private").write_text("private")
        shutil.copytree(self.job / "out", cwd / "out", dirs_exist_ok=True)
        shutil.copyfile(self.job / "receipt.json", cwd / "receipt.json")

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
            run.assert_called_once()
            self.assertFalse(run.call_args.kwargs["cwd"].exists())
        self.assertEqual({p.name for p in self.output.iterdir()}, {"receipt.json", "out"})
        self.assertEqual(validate_bundle(self.output, source=self.source), self.doc)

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
            article._run_codex(self.job, 1800, cancel=cancel)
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
                article._run_codex(staged.job, 0, cancel=Event())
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
            future = pool.submit(article._run_codex, staged.job, 10, cancel=cancel)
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
