"""Exercise the batch dashboard using a synthetic PDF and no external services."""

import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from threading import Event, Lock
from unittest.mock import patch
from uuid import uuid4

from fridica_scholar import article, progress, review, semantic, zotero

if __package__:
    from .test_embedding import uncertain_attributes
else:
    from test_embedding import uncertain_attributes

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/p4/example"


class ProgressTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(redirect_stderr(io.StringIO()))
        self.folder = Path(stack.enter_context(tempfile.TemporaryDirectory())) / zotero.JOBS
        self.folder.mkdir()
        self.batch = self.folder / f"batch-{uuid4()}.json"
        self.page = self.folder / "progress.html"
        self.data = self.folder / "progress.json"
        self.entries = []
        self.job = self.add_job()
        self.parse_id = str(uuid4())
        self.events = []
        stack.enter_context(patch.dict(os.environ, {"SCHOLAR_CONTENT_TOKEN": "secret"}, clear=True))
        stack.enter_context(patch.object(zotero, "check_source"))
        self.provider = stack.enter_context(
            patch.object(article, "_run_provider", side_effect=self.parse)
        )
        self.api = stack.enter_context(
            patch.object(semantic.SemanticLibrary, "_request", side_effect=self.request)
        )

    def add_job(self):
        job = self.folder / f"scholar-{uuid4()}"
        job.mkdir()
        n = len(self.entries) + 23
        source = {
            "manager": "zotero",
            "library": "users/42",
            "key": f"PARENT{n}",
            "attachment_key": f"ATTACH{n}",
            "version": 100,
        }
        (job / "source.json").write_text(json.dumps(source))
        pdf = EXAMPLE / "input.pdf"
        shutil.copyfile(pdf, job / "input.pdf")
        self.entries.append(
            {
                "job": job.name,
                "source": source,
                "sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
            }
        )
        self.batch.write_text(
            json.dumps({"format": "scholar.zotero-batch/1", "jobs": self.entries})
        )
        return job

    def snapshot(self):
        return json.loads(self.data.read_bytes())

    def parse(self, job, timeout, *, cancel):
        self.events.append(self.snapshot())
        self.assertIn('http-equiv="refresh"', self.page.read_text())
        shutil.copytree(EXAMPLE / "out", job / "out", dirs_exist_ok=True)
        shutil.copyfile(EXAMPLE / "receipt.json", job / "receipt.json")

    def request(self, method, endpoint, data=None):
        self.events.append(self.snapshot())
        if method == "POST":
            return {"id": self.parse_id, "ready": True}
        self.assertEqual(method, "GET")
        entry = self.entries[0]
        receipt = json.loads((EXAMPLE / "receipt.json").read_bytes())
        return dict(
            entry["source"],
            parse_id=self.parse_id,
            embedding_ready=True,
            source_sha256=entry["sha256"],
            manifest_sha256=receipt["manifest_sha256"],
        )

    def run_batch(self, *extra, expected=0):
        with (
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            code = semantic.main(
                [
                    "import",
                    "--batch",
                    str(self.batch),
                    "--wait",
                    "0",
                    "--allow-provider",
                    *extra,
                ]
            )
        self.assertEqual(code, expected, err.getvalue())
        self.stderr = err.getvalue()
        return json.loads(out.getvalue()) if out.getvalue() else None

    def test_visible_transitions_and_private_snapshot_survive_cleanup(self):
        entry = self.entries[0]
        metadata = {
            "source": entry["source"],
            "source_sha256": entry["sha256"],
            "title": "<script>Cloud & ice</script>",
        }
        (self.job / "review-metadata.json").write_text(json.dumps(metadata))
        self.assertEqual(self.run_batch()["indexed"], 1)
        self.assertFalse((self.job / "bundle").exists())
        self.assertFalse((self.job / "input.pdf").exists())
        self.assertEqual(
            [s["items"][0]["status"] for s in self.events],
            ["parsing", "uploading", "indexing"],
        )
        result = self.snapshot()
        self.assertEqual(result["format"], "scholar.batch-progress/1")
        self.assertIn(f"progress-{result['batch_id']}.html", self.stderr)
        self.assertEqual(result["state"], "finished")
        self.assertEqual(result["counts"]["indexed"], 1)
        self.assertEqual(result["items"][0]["pages"], 1)
        self.assertEqual(result["items"][0]["flagged_pages"], 0)
        self.assertGreater(result["revision"], self.events[-1]["revision"])
        html = self.page.read_text()
        self.assertIn("&lt;script&gt;Cloud &amp; ice&lt;/script&gt;", html)
        self.assertIn("1 of 1 known pages indexed", html)
        self.assertNotIn("<script>", html)
        self.assertNotIn('http-equiv="refresh"', html)
        for value in (
            "secret",
            "Cloud",
            "PARENT23",
            "users/42",
            self.job.name,
            str(self.folder),
            self.parse_id,
            entry["sha256"],
        ):
            self.assertNotIn(value, self.data.read_text())
        for path in (self.page, self.data):
            archive = self.folder / f"progress-{result['batch_id']}{path.suffix}"
            self.assertEqual(archive.read_bytes(), path.read_bytes())
            if os.name == "posix":
                for private in (path, archive):
                    self.assertEqual(private.stat().st_mode & 0o077, 0)

        # A validated receipt is already indexed even though the CLI skips it.
        self.assertEqual(self.run_batch()["skipped"], 1)
        self.assertEqual(self.snapshot()["counts"]["indexed"], 1)
        self.assertEqual(self.provider.call_count, 1)

    def test_partial_is_flagged_and_linked_to_review(self):
        def partial(job, timeout, *, cancel):
            self.parse(job, timeout, cancel=cancel)
            manifest = job / "out/document.json"
            doc = json.loads(manifest.read_bytes())
            page = doc["pages"][0]
            page.update(state="partial", issues=["math"])
            page["blocks"][3]["issues"] = ["math"]
            manifest.write_text(json.dumps(doc))
            receipt = {
                "status": "partial",
                "page_count": 1,
                "errors": ["page"],
                "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            }
            (job / "receipt.json").write_text(json.dumps(receipt))

        self.provider.side_effect = partial
        self.assertEqual(self.run_batch(expected=1)["failed"], 1)
        self.assertEqual(self.snapshot()["counts"]["review"], 1)
        self.assertEqual(self.snapshot()["items"][0]["flagged_pages"], 1)
        self.assertIn("Cloud cover by latitude", self.page.read_text())
        self.assertIn('href="review.html"', self.page.read_text())
        self.assertIn('href="progress.html"', (self.folder / "review.html").read_text())
        self.api.assert_not_called()

    def test_review_omits_foreign_and_symlinked_dashboards(self):
        outside = self.folder.parent / "other.html"
        outside.write_text(progress._MARKER + "Another batch")
        self.page.write_text("My notes")
        for kind in ("foreign", "symlink"):
            with self.subTest(kind=kind):
                if kind == "symlink":
                    self.page.unlink()
                    self.page.symlink_to(outside)
                review.write(self.folder, semantic._review_job)
                self.assertNotIn('href="progress.html"', (self.folder / "review.html").read_text())

    def test_partial_and_repaired_cards_distinguish_unknowns_from_flagged_pages(self):
        retry = self.folder / f"scholar-{uuid4()}"
        shutil.copytree(self.job, retry)
        equation, figure = uncertain_attributes()
        for job, complete in ((self.job, False), (retry, True)):
            bundle = job / "bundle"
            doc = article.validate_bundle(EXAMPLE, source=job / "input.pdf", destination=bundle)
            page = doc["pages"][0]
            page["blocks"][4]["attributes"] = figure
            formula = page["blocks"][3]
            if complete:
                formula["content"].update(text=None, latex=None)
                formula["attributes"] = equation
            else:
                page.update(state="partial", issues=["math"])
                formula["issues"] = ["math"]
            manifest = json.dumps(doc).encode()
            (bundle / "out/document.json").write_bytes(manifest)
            receipt = bundle / "receipt.json"
            receipt.write_text(
                json.dumps(
                    {
                        "status": "complete" if complete else "partial",
                        "page_count": 1,
                        "errors": [] if complete else ["page"],
                        "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
                    }
                )
            )
            if not complete:
                os.utime(receipt, (10, 10))
                self.run_batch(expected=1)
                item = self.snapshot()["items"][0]
                self.assertEqual((item["status"], item["flagged_pages"]), ("review", 1))
                self.assertEqual(item["attributes"]["unknown"], 1)
            result = review.write(self.folder, semantic._review_job)
            self.assertEqual(result["invalid"], 0)
            self.assertEqual(result["pages"], 0 if complete else 1)
            self.assertEqual(result.get("awaiting_index", 0), int(complete))
            html = (self.folder / "review.html").read_text()
            self.assertIn("p1b5 · scale · unknown", html)
            self.assertIn("p1b5 · peak · inferred", html)
            self.assertEqual("p1b4 · latex · inferred" in html, complete)
            for private in (
                "Hypothesis",
                "-rho",
                "Blurred",
                "panel_a.variable",
                "symbol.rho",
            ):
                self.assertNotIn(private, html + self.page.read_text() + self.data.read_text())
        self.provider.assert_not_called()
        self.api.assert_not_called()

    def test_failed_skipped_and_pending_are_distinct_and_hide_errors(self):
        self.provider.side_effect = ValueError("secret from the provider")
        self.run_batch(expected=1)
        self.assertEqual(self.snapshot()["counts"]["failed"], 1)
        self.assertNotIn("secret", self.data.read_text() + self.page.read_text())
        self.provider.side_effect = self.parse
        with patch.object(zotero, "check_source", side_effect=zotero.MissingDOI()):
            self.run_batch()
        self.assertEqual(self.snapshot()["counts"]["skipped"], 1)
        self.api.side_effect = [
            {"ready": True, "id": self.parse_id},
            dict(self.entries[0]["source"], parse_id=self.parse_id, embedding_ready=False),
        ]
        self.run_batch()
        self.assertEqual(self.snapshot()["state"], "finished")
        self.assertEqual(self.snapshot()["counts"]["pending"], 1)

    def test_interrupt_preserves_cli_exit_code_and_final_snapshot(self):
        self.provider.side_effect = KeyboardInterrupt()
        self.assertIsNone(self.run_batch(expected=130))
        self.assertEqual(self.snapshot()["state"], "interrupted")
        self.assertEqual(self.snapshot()["counts"]["interrupted"], 1)
        self.assertNotIn('http-equiv="refresh"', self.page.read_text())

    def test_dry_run_never_writes(self):
        self.assertEqual(self.run_batch("--dry-run")["ready"], 1)
        self.assertFalse(list(self.folder.glob("*progress*")))
        self.assertNotIn("Batch progress", self.stderr)
        self.provider.assert_not_called()
        self.api.assert_not_called()

    def test_foreign_files_and_links_are_untouched(self):
        existing = self.folder / "personal"
        existing.write_text("private")
        latest_page, latest_data = self.page, self.data
        latest_page.symlink_to(existing)
        latest_data.write_text("unrelated")
        # The provider and upload callbacks can still watch the batch archive.
        self.page = self.folder / f"progress-{self.batch.stem[6:]}.html"
        self.data = self.page.with_suffix(".json")
        self.assertEqual(self.run_batch()["indexed"], 1)
        self.assertTrue(latest_page.is_symlink())
        self.assertEqual(existing.read_text(), "private")
        self.assertEqual(latest_data.read_text(), "unrelated")
        self.assertIn("Could not refresh", self.stderr)

    def test_unrelated_json_preserved_with_a_regular_html_page(self):
        self.assertEqual(self.run_batch()["indexed"], 1)
        previous = self.page.read_bytes()
        self.data.write_text('{"format":"other"}')
        self.assertEqual(self.run_batch()["skipped"], 1)
        self.assertEqual(self.page.read_bytes(), previous)
        self.assertEqual(self.data.read_text(), '{"format":"other"}')
        self.assertEqual(self.stderr.count("Could not refresh"), 1)

    def test_attribute_summary_counts_without_transcriptions_or_reasons(self):
        jobs = semantic._batch_jobs(self.batch)
        doc = json.loads((EXAMPLE / "out/document.json").read_bytes())
        statuses = ["observed", "contextual", "inferred", "unknown", "unknown"]
        doc["pages"][0]["blocks"][-1]["attributes"] = [
            {"status": status, "reason": "private reading"} for status in statuses
        ]
        with progress.track(self.batch, jobs, enabled=True) as report:
            report.update(self.job, "uploading", doc)
            report.update(self.job, "indexed")
        self.assertEqual(
            self.snapshot()["items"][0]["attributes"],
            {"observed": 1, "contextual": 1, "inferred": 1, "unknown": 2},
        )
        self.assertIn("<small>1 inferred · 2 unknown</small>", self.page.read_text())
        self.assertNotIn("private reading", self.data.read_text() + self.page.read_text())

    def test_overlapping_batches_keep_latest_and_separate_archives(self):
        jobs = semantic._batch_jobs(self.batch)
        other = self.folder / f"batch-{uuid4()}.json"
        with progress.track(self.batch, jobs, enabled=True) as older:
            self.assertEqual(self.snapshot()["counts"]["queued"], 1)
            with progress.track(other, jobs, enabled=True) as newer:
                newer.update(self.job, "parsing")
                older.update(self.job, "failed")
                self.assertEqual(self.snapshot()["counts"]["parsing"], 1)
            latest = self.data.read_bytes()
        self.assertEqual(self.data.read_bytes(), latest)
        archive = self.folder / f"progress-{older.batch_id}.json"
        self.assertEqual(json.loads(archive.read_bytes())["counts"]["failed"], 1)
        self.assertEqual(self.snapshot()["run_id"], newer.run_id)

    def test_index_result_visible_while_another_parser_is_busy(self):
        self.add_job()
        lock = Lock()
        started = []
        indexed = Event()
        write = zotero.write_private

        def observe(path, data):
            write(path, data)
            if path == self.data and json.loads(data)["counts"]["pending"]:
                indexed.set()

        def parse(job, timeout, *, cancel):
            with lock:
                slow = bool(started)
                started.append(job)
            if slow:
                self.assertTrue(indexed.wait(5))
            self.parse(job, timeout, cancel=cancel)

        self.provider.side_effect = parse
        with (
            patch.object(zotero, "write_private", observe),
            patch.object(
                semantic.SemanticLibrary,
                "cleanup",
                return_value={"local_parse_removed": False},
            ),
        ):
            self.assertEqual(self.run_batch()["pending"], 2)
