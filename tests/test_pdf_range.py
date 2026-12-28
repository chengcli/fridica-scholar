"""A PDF excerpt is usable only as the selected pages of its original attachment."""

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from fridica_scholar import article, semantic, zotero

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/p4/example"
PDF = EXAMPLE / "input.pdf"
DIGEST = hashlib.sha256(PDF.read_bytes()).hexdigest()
SPAN = {
    "first": 2,
    "last": 2,
    "total": 3,
    "original_sha256": "a" * 64,
    "original_md5": "b" * 32,
    "excerpt_sha256": DIGEST,
}


class PDFRangeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = Path(tmp.name) / zotero.JOBS / f"scholar-{uuid4()}"
        self.job.mkdir(parents=True)
        self.pdf = self.job / "input.pdf"
        shutil.copyfile(PDF, self.pdf)
        self.portable = {
            "manager": "zotero",
            "library": "users/42",
            "key": "PARENT23",
            "attachment_key": "ATTACH23",
            "version": 77,
            "doi": "10.1234/article",
            "paper_id": str(uuid4()),
        }
        self.source = dict(self.portable, client_version=11, pdf_range=SPAN.copy())
        self.client = semantic.SemanticLibrary(token="library", private=True)
        self.request = self.client._request = Mock()
        self.parent = {"itemType": "journalArticle", "DOI": self.source["doi"]}
        self.attachment = {
            "itemType": "attachment",
            "parentItem": self.source["key"],
            "linkMode": "imported_file",
            "contentType": "application/pdf",
            "version": 11,
            "md5": SPAN["original_md5"],
        }
        records = {self.source["key"]: self.parent, self.source["attachment_key"]: self.attachment}
        desktop = patch.object(zotero, "_record", side_effect=lambda library, key: records[key])
        self.desktop = desktop.start()
        self.addCleanup(desktop.stop)

    def save(self):
        (self.job / "source.json").write_text(json.dumps(self.source))

    def test_only_excerpt_digest_and_portable_binding_reach_server(self):
        self.source["doi_origin"] = "library"
        plan = dict(status="parse", lease=str(uuid4()), **self.portable)
        self.request.side_effect = [plan, {"ready": True}]
        self.client.upload(EXAMPLE, self.source, pdf=self.pdf)
        self.assertEqual(self.desktop.call_count, 2)
        self.assertEqual(self.request.call_count, 2)
        for call in self.request.call_args_list:
            body = call.args[2]
            self.assertEqual(body["source"], self.portable)
            self.assertEqual(body["source_sha256"], DIGEST)
            self.assertNotIn(SPAN["original_sha256"], json.dumps(body))
            self.assertNotIn(SPAN["original_md5"], json.dumps(body))
        self.assertEqual(self.source["pdf_range"], SPAN)

    def test_invalid_or_ambiguous_bindings_fail_before_either_service(self):
        for change in (
            {"first": 0},
            {"first": True},
            {"last": 1},
            {"last": 4},
            {"total": 2.0},
            {"total": 2**53},
            {"first": 1, "last": 3},
            {"total": 1001},
            {"original_sha256": DIGEST},
            {"original_md5": "A" * 32},
            {"excerpt_sha256": None},
            {"original_sha256": "x" * 64},
            {"original_md5": "a" * 31},
            {"extra": 1},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.client.plan(dict(self.source, pdf_range={**SPAN, **change}))
        for change in (
            {"manager": "other"},
            {"pdf_range": None},
            {"pdf_range": []},
            {"pdf_range": {}},
            {"doi": "10.1234/Upper"},
            {"doi": "invalid"},
            {"key": "bad key"},
            {"library": "local/.."},
            {"version": 2**53},
            {"client_version": True},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.client.plan({**self.source, **change})
        del self.source["doi"]
        with self.assertRaises(ValueError):
            self.client.plan(self.source)
        self.desktop.assert_not_called()
        self.request.assert_not_called()

    def test_live_check_uses_original_md5_and_attachment_counter(self):
        for record, change in (
            (
                self.attachment,
                {"md5": hashlib.md5(PDF.read_bytes(), usedforsecurity=False).hexdigest()},
            ),
            (self.attachment, {"version": 77}),
            (self.parent, {"DOI": "10.1234/other"}),
        ):
            with patch.dict(record, change), self.assertRaises(ValueError):
                self.client.upload(EXAMPLE, self.source, pdf=self.pdf)
        del self.source["client_version"]
        self.attachment["md5"] = None
        with self.assertRaisesRegex(ValueError, "PDF differs"):
            self.client.upload(EXAMPLE, self.source, pdf=self.pdf)
        self.request.assert_not_called()

    def test_local_and_offline_uploads_require_matching_pdf_without_desktop(self):
        with self.assertRaisesRegex(ValueError, "--pdf"):
            self.client.upload(EXAMPLE, self.source, check_zotero=False)
        for change in ({"last": 3}, {"excerpt_sha256": "0" * 64}):
            source = dict(self.source, pdf_range={**SPAN, **change})
            with self.assertRaisesRegex(ValueError, "excerpt"):
                self.client.upload(EXAMPLE, source, pdf=self.pdf, check_zotero=False)
            with self.assertRaisesRegex(ValueError, "excerpt"):
                self.client.upload(EXAMPLE, dict(source, library="local/A1"), pdf=self.pdf)
        self.desktop.assert_not_called()
        self.request.assert_not_called()

    def test_local_import_and_dry_run_check_the_pages_before_parsing(self):
        self.source["library"] = "local/A1"
        self.source["pdf_range"]["last"] = 3
        self.save()
        args = SimpleNamespace(allow_provider=True, dry_run=True)
        entry = {"source": self.source, "sha256": DIGEST, "job": self.job.name}
        with self.assertRaisesRegex(ValueError, "page count"):
            semantic._batch_item(args, self.job, entry)
        with patch.object(semantic, "parse_pdf") as parse:
            with self.assertRaisesRegex(ValueError, "page count"):
                semantic._upload_job(self.client, args, self.job)
            parse.assert_not_called()
        self.source["pdf_range"].update(last=2, total=1000)
        self.save()
        self.assertEqual(semantic._batch_item(args, self.job, entry)["status"], "ready")
        self.desktop.assert_not_called()
        self.request.assert_not_called()

    def test_original_digest_cannot_reserve_or_authorize_batch(self):
        original = SPAN["original_sha256"]
        with self.assertRaisesRegex(ValueError, "digest"):
            self.client.plan(self.source, source_sha256=original)
        batch = self.job.parent / f"batch-{uuid4()}.json"
        entry = {"source": self.source, "sha256": original, "job": self.job.name}
        batch.write_text(json.dumps({"format": "scholar.zotero-batch/1", "jobs": [entry]}))
        with self.assertRaisesRegex(ValueError, "digest"):
            semantic._batch_jobs(batch)
        self.request.assert_not_called()

    def test_single_local_import_requires_consent_and_pins_the_export_for_the_parser(self):
        self.source["library"] = "local/A1"
        self.save()
        args = SimpleNamespace(allow_provider=False)
        client = semantic.SemanticLibrary(token="content")
        with patch.object(semantic, "parse_pdf") as parse, patch.object(semantic, "_upload_bundle"):
            with self.assertRaisesRegex(ValueError, "--allow-provider"):
                semantic._upload_job(client, args, self.job)
            parse.assert_not_called()
            args.allow_provider = True
            semantic._upload_job(client, args, self.job)
            parse.assert_called_once_with(
                self.pdf, self.job / "bundle", allow_provider=True, expected_sha256=DIGEST
            )
        self.desktop.assert_not_called()

    def test_review_and_cleanup_require_bound_excerpt_without_reopening_pymupdf(self):
        bundle = self.job / "bundle"
        shutil.copytree(EXAMPLE / "out", bundle / "out")
        shutil.copyfile(EXAMPLE / "receipt.json", bundle / "receipt.json")
        receipt = json.loads((bundle / "receipt.json").read_bytes())
        parse_id = str(uuid4())
        self.request.return_value = dict(
            self.portable,
            embedding_ready=True,
            parse_id=parse_id,
            manifest_sha256=receipt["manifest_sha256"],
            source_sha256=DIGEST,
        )
        with patch.object(article, "_pdf", side_effect=AssertionError):
            for change in ({"last": 3}, {"excerpt_sha256": "0" * 64}):
                self.source["pdf_range"] = {**SPAN, **change}
                self.save()
                with self.assertRaisesRegex(ValueError, "excerpt"):
                    semantic._review_job(self.job)
                with self.assertRaisesRegex(ValueError, "excerpt"):
                    self.client.cleanup(self.job, parse_id)
                self.assertTrue(self.pdf.exists())
                self.assertFalse((self.job / "indexed.json").exists())
            self.source["pdf_range"] = SPAN
            self.save()
            self.assertEqual(semantic._review_job(self.job), (self.source, None))
            self.assertTrue(self.client.cleanup(self.job, parse_id)["local_parse_removed"])
        self.assertFalse(self.pdf.exists())
        notice = json.loads(self.job.with_suffix(".indexed.json").read_bytes())
        self.assertEqual(notice, {"source": self.source, "source_sha256": DIGEST})
