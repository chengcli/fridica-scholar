"""Exercise connected and batch-scoped review indexing with synthetic Zotero jobs."""

import io
import json
import os
import shutil
import time
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from unittest.mock import patch
from uuid import uuid4

from fridica_scholar import layers, review_app, semantic, zotero

if __package__:
    from . import test_review_app
else:
    import test_review_app


class RepairIndexTests(unittest.TestCase):
    def setUp(self):
        self.paper = test_review_app.ReviewAppTests()
        self.addCleanup(self.paper.doCleanups)
        self.paper.setUp()
        self.job = self.paper.job
        self.folder = self.paper.folder
        source_file = self.job / "source.json"
        self.source = semantic._source(source_file)
        self.source.update(doi="10.1234/clouds", paper_id=str(uuid4()))
        source_file.write_text(json.dumps(self.source))
        os.utime(self.job / "bundle/receipt.json", (10, 10))
        self.digest = self.paper.doc["source_sha256"]
        self.batch = self.folder / f"batch-{uuid4()}.json"
        self.manifest = {
            "format": "scholar.zotero-batch/1",
            "jobs": [{"job": self.job.name, "source": self.source, "sha256": self.digest}],
        }
        self.batch.write_text(json.dumps(self.manifest))
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"SCHOLAR_CONTENT_TOKEN": "test"}, clear=True))
        self.request = stack.enter_context(patch.object(semantic.SemanticLibrary, "_request"))
        self.check = stack.enter_context(patch.object(zotero, "check_source"))

    def recover(self, *, index=True, audit=True):
        options = {"index_repairs": self.batch} if index else {}
        item = self.paper.load(allow_provider=True, **options)
        self.app = self.paper.app
        self.paper.decide(item, "accept", "Private decision note")
        attr = {
            "name": "interpretation",
            "status": "unknown",
            "value": None,
            "sources": [],
            "reason": "Faded",
        }
        report = {
            "source_sha256": self.digest,
            "checked_pages": [1],
            "checked_repairs": ["p1b5"],
            "verdict": "pass",
            "findings": [],
        }
        replies = [
            {"assessments": [{"block_id": "p1b5", "attributes": [attr]}]},
            report if audit else ValueError("audit failed"),
        ]
        with patch.object(layers, "_pass", side_effect=replies):
            return self.app._recover(*self.app._next())

    def test_cli_requires_an_interactive_session_and_selected_batches(self):
        args = ["review", str(self.folder), "--index-repairs", str(self.batch)]
        other = self.folder / f"batch-{uuid4()}.json"
        with redirect_stderr(io.StringIO()), patch.object(review_app, "serve") as serve:
            for flags in ([], ["--prune"]):
                with self.subTest(flags=flags), self.assertRaises(SystemExit) as err:
                    semantic.main(args + flags)
                self.assertEqual(err.exception.code, 2)
            serve.assert_not_called()
            serve.return_value = None
            with redirect_stdout(io.StringIO()):
                # A reviewer's own acceptance needs no provider, so neither does sending it.
                semantic.main(args + ["--serve"])
                self.assertEqual(serve.call_args.kwargs["index_repairs"], [self.batch])
                self.assertFalse(serve.call_args.kwargs["allow_provider"])
                semantic.main(args + ["--index-repairs", str(other), "--serve"])
            self.assertEqual(serve.call_args.kwargs["index_repairs"], [self.batch, other])
        # The same paper in two selected batches leaves no single export to answer for it.
        other.write_text(json.dumps(self.manifest))
        for batches in ([], [self.batch, self.batch], [self.batch, other]):
            with self.subTest(batches=batches), self.assertRaises(ValueError):
                self.paper.load(index_repairs=batches)
        other.unlink()
        self.assertEqual(self.paper.load(index_repairs=[self.batch])["index_repair"], True)
        del self.source["doi"]
        self.batch.write_text(json.dumps(self.manifest))
        with self.assertRaises(ValueError):
            self.paper.load(allow_provider=True, index_repairs=self.batch)

    def uploads(self):
        return sum(c.args[:2] == ("POST", "content/uploads") for c in self.request.call_args_list)

    def test_repair_saved_by_an_earlier_session_is_sent_once(self):
        job = self.recover(index=False)
        self.request.assert_not_called()
        index = self.paper.load(index_repairs=[self.batch]) and self.paper.app.indexer
        self.request.side_effect = ConnectionError()
        with redirect_stderr(io.StringIO()) as log:
            index.poll()
            self.assertIn("Found 1 saved repairs", log.getvalue())
            index.poll()
        # Scholar was unreachable. The repair stays saved and is tried again later.
        self.assertEqual((self.uploads(), index.pending, index.refused), (1, {}, set()))
        index.poll()
        self.assertEqual(self.uploads(), 1)
        self.assertGreater(index.due, time.monotonic())
        index.due = 0.0
        parse_id = str(uuid4())

        def scholar(method, path, *data):
            if (method, path) == ("POST", "content/uploads"):
                self.assertEqual(data[0]["source"], self.source)
                return {"id": parse_id, "ready": True}
            raise ConnectionError

        self.request.side_effect = scholar
        with redirect_stderr(io.StringIO()):
            for _ in range(2):
                index.poll()
        self.assertEqual((self.uploads(), index.pending[job][0]), (2, parse_id))
        index.due = 0.0
        for _ in range(3):
            with redirect_stderr(io.StringIO()):
                index.poll()
        self.assertEqual(self.uploads(), 2)

    def test_saved_repair_that_scholar_refuses_is_kept_and_left_alone(self):
        job = self.recover(index=False)
        index = self.paper.load(index_repairs=[self.batch]) and self.paper.app.indexer
        self.request.side_effect = semantic.LibraryError(409, "private conflict")
        with redirect_stderr(io.StringIO()) as log:
            for _ in range(2):
                index.poll()
            index.due = 0.0
            for _ in range(3):
                index.poll()
        self.assertEqual((self.uploads(), index.refused), (1, {job}))
        self.assertNotIn("private conflict", log.getvalue())
        self.assertTrue((job / "bundle/out/document.json").exists())

    def test_saved_partial_or_superseded_work_is_never_sent(self):
        self.recover(index=False, audit=False)
        index = self.paper.load(index_repairs=[self.batch]) and self.paper.app.indexer
        with redirect_stderr(io.StringIO()):
            for _ in range(3):
                index.poll()
        self.request.assert_not_called()

    def test_reviewer_acceptance_is_sent_without_provider_permission(self):
        item = self.paper.escalate()
        self.request.assert_not_called()
        item = self.paper.load(index_repairs=[self.batch])
        self.assertTrue(item["index_repair"])
        self.paper.decide(item, "approve")
        self.request.return_value = {"id": str(uuid4()), "ready": True}
        app = self.paper.app
        job = app._recover(*app._next())
        self.assertEqual((self.uploads(), list(app.indexer.pending)), (1, [job]))

    def test_only_the_verified_repair_is_cleaned_after_embedding(self):
        parse_id = str(uuid4())
        self.request.return_value = {"id": parse_id, "ready": True}
        job = self.recover()
        self.check.assert_called_once_with(
            self.source,
            job / "input.pdf",
            expected_sha256=self.digest,
            require_doi=True,
        )
        method, path, data = self.request.call_args.args
        self.assertEqual((method, path), ("POST", "content/uploads"))
        self.assertEqual(data["source"], self.source)
        self.assertNotIn("Private decision note", json.dumps(data))
        (case,) = self.app.cases.values()
        self.app.indexer.submit(case, job, lambda: True)
        self.request.assert_called_once()
        status = {
            **self.source,
            "parse_id": parse_id,
            "source_sha256": self.digest,
            "manifest_sha256": data["receipt"]["manifest_sha256"],
            "embedding_ready": False,
        }
        self.request.side_effect = [
            ConnectionError(),
            semantic.LibraryError(503, "Unavailable"),
            status,
            dict(status, embedding_ready=True),
        ]
        self.assertFalse(self.app.indexer.poll())
        self.assertFalse(self.app.indexer.poll())
        self.assertFalse(self.app.indexer.poll())
        self.assertTrue((job / "input.pdf").exists())
        self.assertFalse((job / "indexed.json").exists())
        self.assertTrue(self.app.indexer.poll())
        self.assertFalse((job / "input.pdf").exists())
        self.assertEqual(semantic._indexed_receipt(job)["parse_id"], parse_id)
        self.assertTrue((self.job / "input.pdf").exists())
        self.assertFalse((self.job / "indexed.json").exists())
        self.assertFalse(self.app.indexer.poll())
        self.assertEqual(self.request.call_count, 5)
        self.assertEqual(sum(c.args[0] == "POST" for c in self.request.call_args_list), 1)

    def test_invalid_upload_id_cannot_reach_cleanup(self):
        self.request.return_value = {"id": "bad-id", "ready": True}
        with redirect_stderr(io.StringIO()):
            job = self.recover()
            self.assertFalse(self.app.indexer.poll())
        self.request.assert_called_once()
        self.assertTrue((job / "input.pdf").exists())

    def test_provider_permission_alone_keeps_repairs_local(self):
        job = self.recover(index=False)
        self.assertTrue((job / "input.pdf").exists())
        self.request.assert_not_called()

    def test_failed_audit_retains_partial_without_upload(self):
        job = self.recover(audit=False)
        self.assertEqual(
            json.loads((job / "bundle/receipt.json").read_bytes())["status"], "partial"
        )
        self.request.assert_not_called()

    def test_failed_upload_preserves_completed_repair(self):
        self.request.side_effect = OSError("private error")
        with redirect_stderr(io.StringIO()) as log:
            job = self.recover()
        self.request.assert_called_once()
        self.assertNotIn("private error", log.getvalue())
        self.assertTrue((job / "bundle/out/document.json").exists())
        self.assertFalse((job / "indexed.json").exists())

    def test_recheck_scope_and_decision_before_upload(self):
        job = self.recover(index=False)
        (case,) = self.app.cases.values()
        index = review_app.App(
            self.folder,
            semantic._review_job,
            allow_provider=True,
            index_repairs=self.batch,
        ).indexer
        index.submit(case, job, lambda: False)
        for change in ({"sha256": "0" * 64}, {"source": dict(self.source, version=2)}):
            with self.subTest(change=change):
                entry = self.manifest["jobs"][0] | change
                self.batch.write_text(json.dumps(dict(self.manifest, jobs=[entry])))
                index.submit(case, job, lambda: True)
        self.batch.write_text(json.dumps(self.manifest))
        other = self.folder / f"scholar-{uuid4()}"
        shutil.copytree(self.job, other)
        os.utime(job / "bundle/receipt.json", (20, 20))
        os.utime(other / "bundle/receipt.json", (30, 30))
        index.submit(case, job, lambda: True)
        os.utime(other / "bundle/receipt.json", (10, 10))
        (other / "source.json").write_text(json.dumps(dict(self.source, attachment_key="OTHER123")))
        receipt = {"parse_id": str(uuid4()), "source_sha256": self.digest}
        (other / "indexed.json").write_text(json.dumps(receipt))
        index.submit(case, job, lambda: True)
        self.request.assert_not_called()

    def unbound(self, *, legacy=False):
        job = self.recover(index=False)
        source = {k: v for k, v in self.source.items() if k not in ("doi", "paper_id")}
        for path in (job, self.job):
            (path / "source.json").write_text(json.dumps(source))
        self.manifest["jobs"][0]["source"] = source
        self.batch.write_text(json.dumps(self.manifest))
        marker = job / "review-metadata.json"
        info = json.loads(marker.read_bytes())
        info["source"] = source
        if legacy:
            del info["copy_of"]
        marker.write_text(json.dumps(info))
        return job, source

    def connected(self):
        return review_app.App(self.folder, semantic._review_job).indexer

    def test_connected_review_with_scan_warnings_without_exports(self):
        os.environ["SCHOLAR_LIBRARY_TOKEN"] = "account"
        scan = self.folder / "pdf-scan-users-42-PARENT24.json"
        scan.write_text(
            json.dumps(
                {
                    "format": "scholar.pdf-scan/1",
                    "library": "users/42",
                    "key": "PARENT24",
                    "title": "No export",
                    "warnings": [{"kind": "mismatch"}],
                }
            )
        )
        app = review_app.App(self.folder, semantic._review_job)
        app.rebuild()
        items = json.loads(app.get("/items")[1])["items"]
        self.assertEqual(len(items), 2)
        for item in items:
            self.assertEqual(item["index_repair"], item["title"] != "No export")
        self.request.assert_not_called()

    def test_resume_unbound_legacy_repair_without_uploading_twice(self):
        job, raw = self.unbound(legacy=True)
        os.environ["SCHOLAR_TOKEN"] = "metadata"
        parse = str(uuid4())
        row = {"id": self.source["paper_id"], "doi": self.source["doi"], "external_items": [raw]}
        status = dict(
            self.source,
            parse_id=parse,
            manifest_sha256=json.loads((job / "bundle/receipt.json").read_bytes())[
                "manifest_sha256"
            ],
            source_sha256=self.digest,
            embedding_ready=True,
        )
        with patch.object(semantic.Library, "papers", return_value=[row]):
            index = self.connected()
            self.request.side_effect = [{"id": parse, "ready": True}, ConnectionError(), status]
            index.poll()
            index.poll()
            self.assertTrue((job / "review-index.json").exists())
            self.assertEqual(self.request.call_args_list[0].args[2]["source"], self.source)
            self.assertEqual(semantic._source(job / "source.json"), raw)
            index = self.connected()
            index.poll()
            self.assertTrue(index.poll())
        self.assertEqual(self.uploads(), 1)
        self.assertFalse((job / "review-index.json").exists())
        self.assertFalse((job / "input.pdf").exists())
        self.assertTrue((self.job / "input.pdf").exists())
        notice = json.loads((self.folder / f"{job.name}.indexed.json").read_bytes())
        self.assertEqual(notice["source"], raw)

    def test_private_reuse_waits_for_ready_and_keeps_distinct_local_files(self):
        job, _raw = self.unbound()
        os.environ["SCHOLAR_LIBRARY_TOKEN"] = "account"
        index = self.connected()
        parse = str(uuid4())
        plan = {
            "status": "embedding",
            "parse_id": parse,
            "doi": self.source["doi"],
            "paper_id": self.source["paper_id"],
        }
        self.request.side_effect = [
            plan,
            plan,
            plan,
            dict(plan, status="ready", profile_id="b" * 64),
            dict(plan, embedding_ready=True, profile_id="b" * 64),
        ]
        index.poll()
        index.poll()
        self.assertFalse((job / "indexed.json").exists())
        self.assertTrue(index.poll())
        self.assertTrue(semantic._indexed_receipt(job)["reused"])
        self.assertTrue((job / "input.pdf").exists())
        for call in self.request.call_args_list:
            self.assertNotIn("uploads", call.args[1])
            if call.args[0] == "POST":
                self.assertNotIn("refresh", call.args[2])

    def test_auto_index_requires_verified_binding_and_can_be_disabled(self):
        job, _raw = self.unbound()
        os.environ["SCHOLAR_LIBRARY_TOKEN"] = "account"
        self.assertIsNone(
            review_app.App(self.folder, semantic._review_job, index_repairs=False).indexer
        )
        self.request.return_value = {
            "status": "parse",
            "paper_id": str(uuid4()),
            "doi": "10.1234/different",
        }
        index = self.connected()
        with redirect_stderr(io.StringIO()):
            index.poll()
            index.poll()
        self.assertIn(job, index.refused)
        self.assertTrue((job / "input.pdf").exists())
        self.request.assert_called_once()
        self.check.assert_not_called()

    def test_unbound_private_repair_waits_for_lease_and_checks_status_identity(self):
        job, raw = self.unbound()
        os.environ["SCHOLAR_LIBRARY_TOKEN"] = "account"
        plan = {"paper_id": self.source["paper_id"], "doi": self.source["doi"]}
        parse_id = str(uuid4())
        self.request.side_effect = [
            dict(plan, status="wait"),
            dict(plan, status="parse"),
            dict(plan, status="parse", lease=str(uuid4())),
            {"ready": True, "id": parse_id},
            dict(
                self.source,
                parse_id=parse_id,
                paper_id=str(uuid4()),
                embedding_ready=True,
                source_sha256=self.digest,
                manifest_sha256=json.loads((job / "bundle/receipt.json").read_bytes())[
                    "manifest_sha256"
                ],
            ),
        ]
        index = self.connected()
        with redirect_stderr(io.StringIO()):
            index.poll()
            index.poll()
            self.assertFalse(index.refused)
            self.assertFalse(index.pending)
            index.due = 0
            index.poll()
            index.poll()
        self.assertEqual(self.request.call_args_list[0].args[2], {"source": raw})
        self.assertEqual(self.request.call_args_list[3].args[2]["source"], self.source)
        self.assertIn(job, index.refused)
        self.assertTrue((job / "input.pdf").exists())
        self.assertFalse((job / "indexed.json").exists())

    def test_saved_repair_needs_source_and_exact_older_export_or_copy_label(self):
        job, raw = self.unbound(legacy=True)
        os.environ["SCHOLAR_TOKEN"] = "metadata"
        index = self.connected()
        self.assertEqual(index._saved(), [job])
        self.manifest["jobs"][0]["sha256"] = "a" * 64
        self.batch.write_text(json.dumps(self.manifest))
        self.assertEqual(index._saved(), [])
        self.manifest["jobs"][0].update(sha256=self.digest, job=job.name)
        self.batch.write_text(json.dumps(self.manifest))
        self.assertEqual(index._saved(), [])
        self.batch.unlink()
        self.assertEqual(index._saved(), [])
        marker = job / "review-metadata.json"
        info = json.loads(marker.read_bytes())
        marker.write_text(
            json.dumps(dict(info, source=dict(raw, version=2), copy_of=self.job.name))
        )
        self.assertEqual(index._saved(), [])
        self.request.assert_not_called()

    def test_corrupt_pending_receipt_never_causes_resubmission_or_cleanup(self):
        job = self.recover(index=False)
        os.environ["SCHOLAR_URL"] = "http://127.0.0.1:8710"
        self.request.side_effect = [{"ready": True, "id": str(uuid4())}, ConnectionError()]
        index = self.connected()
        with redirect_stderr(io.StringIO()):
            index.poll()
            index.poll()
            ticket = job / "review-index.json"
            receipt = json.loads(ticket.read_bytes())
            self.assertNotIn("test", receipt.values())
            ticket.write_text(json.dumps(dict(receipt, source_sha256="0" * 64)))
            index = self.connected()
            index.poll()
            index.poll()
        self.assertEqual(self.request.call_count, 2)
        self.assertIn(job, index.refused)
        self.assertTrue((job / "input.pdf").exists())
        self.assertFalse((job / "indexed.json").exists())

    def test_local_only_and_automatic_cli_modes_are_distinct(self):
        os.environ["SCHOLAR_LIBRARY_TOKEN"] = "account"
        args = ["review", str(self.folder), "--serve"]
        with (
            patch.object(review_app, "serve", return_value=None) as serve,
            redirect_stdout(io.StringIO()),
        ):
            semantic.main(args)
            self.assertIsNone(serve.call_args.kwargs["index_repairs"])
            semantic.main(args + ["--no-index-repairs"])
            self.assertIs(serve.call_args.kwargs["index_repairs"], False)
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                semantic.main(args + ["--no-index-repairs", "--index-repairs", str(self.batch)])
