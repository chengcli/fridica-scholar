"""Check desktop and synced Zotero counters with a synthetic PDF and no live services."""

import hashlib
import io
import json
import os
import shutil
import signal
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from threading import Barrier, Event, current_thread, main_thread
from unittest.mock import Mock, call, patch
from uuid import uuid4

from fridica_scholar import article, semantic, zotero

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/p4/example"
PDF = EXAMPLE / "input.pdf"
SOURCE = {
    "manager": "zotero",
    "library": "users/42",
    "key": "PARENT23",
    "attachment_key": "ATTACH23",
    "version": 20931,
}


def item(key, version, **data):
    return {
        "key": key,
        "version": version,
        "library": {"type": "user", "id": 42},
        "data": {"key": key, "version": version, **data},
    }


class ZoteroVersionTests(unittest.TestCase):
    def setUp(self):
        self.parent = item(SOURCE["key"], 99, itemType="journalArticle")
        self.pdf = item(
            SOURCE["attachment_key"],
            11011,
            itemType="attachment",
            parentItem=SOURCE["key"],
            linkMode="imported_file",
            contentType="application/pdf",
            md5=hashlib.md5(PDF.read_bytes(), usedforsecurity=False).hexdigest(),
        )
        self.source = dict(SOURCE, client_version=11011)
        self.client = semantic.SemanticLibrary(token="content")
        self.request = self.client._request = Mock(return_value={"ready": True})
        patcher = patch.object(zotero, "HTTPConnection")
        self.http = patcher.start()
        self.addCleanup(patcher.stop)
        self.response = self.http.return_value.getresponse.return_value
        self.response.status = 200
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "source.json"

    def records(self):
        self.response.read.side_effect = [json.dumps(r).encode() for r in (self.parent, self.pdf)]

    def test_indexing_uses_publication_doi_from_live_parent(self):
        for doi in (None, "", "10.12/bad", "10.1234/a b", "doi:10.48550/arXiv.bad"):
            with self.subTest(doi=doi), patch.dict(self.parent["data"], DOI=doi):
                self.records()
                with self.assertRaises(zotero.MissingDOI):
                    self.client.upload(EXAMPLE, self.source, pdf=PDF, require_doi=True)
        self.request.assert_not_called()
        self.parent["data"]["DOI"] = " HTTPS://doi.org/10.1234/Paper "
        self.records()
        source = dict(self.source, doi="10.1234/other")
        with self.assertRaisesRegex(ValueError, "DOI changed"):
            self.client.upload(EXAMPLE, source, pdf=PDF, require_doi=True)
        self.request.assert_not_called()
        self.records()
        source.update(doi="10.1234/paper")
        self.client.upload(EXAMPLE, source, pdf=PDF, require_doi=True)
        self.request.assert_called_once()
        self.assertEqual(self.request.call_args.args[2]["source"]["doi"], source["doi"])

    def test_only_synced_version_reaches_scholar(self):
        for synced, local in [(20931, 11011), (4, 4), (0, 0), (0, 18)]:
            with self.subTest(synced=synced, local=local):
                self.pdf["version"] = self.pdf["data"]["version"] = local
                self.records()
                portable = dict(
                    SOURCE, version=synced, paper_id="18d6d169-acf6-4867-a3b5-f36e29fead91"
                )
                binding = dict(portable, client_version=local)
                self.client.upload(EXAMPLE, binding, pdf=PDF)
                self.assertEqual(self.request.call_args.args[2]["source"], portable)
                self.assertEqual(binding, dict(portable, client_version=local))

    def test_shortfall_requires_a_clear_page_range_and_blocks_reservation(self):
        pdf = self.path.with_name("input.pdf")
        shutil.copyfile(PDF, pdf)
        self.parent["data"].update(DOI="10.1234/clouds", pages="S1633 – S1656")
        self.records()
        with self.assertRaisesRegex(zotero.IncompletePDF, "1 of 24 pages"):
            self.client.upload(EXAMPLE, self.source, pdf=pdf, require_doi=True)
        self.request.assert_not_called()
        self.assertFalse(pdf.with_name("pdf-warning.json").exists())
        for pages in (None, "", "1633", "1633–56", "1-24, 29", "1–3", "A1-B24"):
            with self.subTest(pages=pages), patch.dict(self.parent["data"], pages=pages):
                self.records()
                self.assertTrue(
                    zotero.check_source(self.source, pdf, require_doi=True)["pdf_matches"]
                )

    def test_arxiv_doi_qualifies_with_or_without_a_linked_journal_doi(self):
        arxiv = "10.48550/arxiv.2501.12345"
        self.parent["data"]["DOI"] = "https://doi.org/10.48550/arXiv.2501.12345v2"
        source = dict(self.source, doi=arxiv, paper_id=str(uuid4()))
        self.records()
        self.client.upload(EXAMPLE, source, pdf=PDF, require_doi=True)
        self.assertEqual(self.request.call_args.args[2]["source"]["doi"], arxiv)
        source.update(doi="10.1000/published", doi_origin="library", arxiv_doi=arxiv)
        self.records()
        self.client.upload(EXAMPLE, source, pdf=PDF, require_doi=True)
        portable = self.request.call_args.args[2]["source"]
        self.assertEqual(portable["doi"], "10.1000/published")
        self.assertNotIn("arxiv_doi", portable)
        with self.assertRaises(ValueError):
            semantic._source(dict(source, doi_origin="crossref"))
        self.parent["data"]["DOI"] = "10.48550/arXiv.2601.55555"
        self.records()
        with self.assertRaisesRegex(ValueError, "DOI changed"):
            self.client.upload(EXAMPLE, source, pdf=PDF, require_doi=True)

    def test_resolved_doi_bound_to_scholar_uuid_survives_blank_zotero_field(self):
        for origin in ("library", "crossref", "datacite"):
            doi = "10.48550/arxiv.2501.12345" if origin == "datacite" else "10.1234/paper"
            portable = dict(SOURCE, paper_id=str(uuid4()), doi=doi)
            with self.assertRaisesRegex(ValueError, "UUID and DOI"):
                semantic._source(
                    dict(portable, doi_origin="datacite" if origin != "datacite" else "crossref")
                )
            source = dict(portable, client_version=11011, doi_origin=origin)
            self.records()
            self.client.upload(EXAMPLE, source, pdf=PDF, require_doi=True)
            self.assertEqual(self.request.call_args.args[2]["source"], portable)
            with patch.dict(self.parent["data"], DOI="10.1234/other"):
                self.records()
                with self.assertRaisesRegex(ValueError, "DOI changed"):
                    self.client.upload(EXAMPLE, source, pdf=PDF, require_doi=True)
        for missing in ("doi", "paper_id"):
            with self.assertRaisesRegex(ValueError, "UUID and DOI"):
                semantic._source({k: v for k, v in source.items() if k != missing})
        with self.assertRaisesRegex(ValueError, "UUID and DOI"):
            semantic._source(dict(source, doi_origin="untrusted"))

    def test_stale_or_unrelated_attachment_stops_before_reservation(self):
        for changed in (
            {"md5": "0" * 32},
            {"parentItem": "OTHER123"},
            {"linkMode": "linked_file"},
            {"deleted": True},
            {"key": "OTHER123"},
            {"contentType": "text/plain"},
        ):
            with self.subTest(changed=changed), patch.dict(self.pdf["data"], changed):
                self.records()
                with self.assertRaises(ValueError):
                    self.client.upload(EXAMPLE, self.source, pdf=PDF)
        self.records()
        with self.assertRaisesRegex(ValueError, "client version"):
            self.client.upload(EXAMPLE, dict(self.source, client_version=20931), pdf=PDF)
        self.response.status = 302
        with self.assertRaisesRegex(ValueError, "302"):
            self.client.upload(EXAMPLE, self.source, pdf=PDF)
        self.request.assert_not_called()

    def test_invalid_client_counter_never_contacts_either_service(self):
        for invalid in (True, -1, None, "11011", 2**53):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.client.upload(EXAMPLE, dict(SOURCE, client_version=invalid), pdf=PDF)
        with self.assertRaises(ValueError):
            self.client.upload(EXAMPLE, dict(self.source, manager="other"), pdf=PDF)
        self.http.assert_not_called()
        self.request.assert_not_called()

    @patch.dict(os.environ, {}, clear=True)
    def test_legacy_group_export_preflight_needs_no_token(self):
        self.path.write_text(json.dumps(dict(SOURCE, library="groups/42")))
        self.parent["library"]["type"] = self.pdf["library"]["type"] = "group"
        self.records()
        with redirect_stdout(io.StringIO()) as output:
            semantic.main(["check-zotero", "--source", str(self.path), "--pdf", str(PDF)])
        self.assertEqual(
            json.loads(output.getvalue()),
            {
                "synced_version": 20931,
                "local_api_version": 11011,
                "client_version_checked": False,
                "pdf_matches": True,
            },
        )
        self.assertEqual(
            self.http.return_value.request.call_args_list,
            [
                call("GET", f"/api/groups/42/items/{key}", headers={"Zotero-API-Version": "3"})
                for key in (SOURCE["key"], SOURCE["attachment_key"])
            ],
        )

    @patch.dict(os.environ, {"SCHOLAR_CONTENT_TOKEN": "content"}, clear=True)
    def test_cli_checks_by_default_and_allows_explicit_offline_upload(self):
        raw = json.dumps(self.source)
        self.path.write_text(raw)
        args = ["upload", str(EXAMPLE), "--source", str(self.path), "--pdf", str(PDF)]
        self.records()
        with (
            patch.object(semantic.SemanticLibrary, "_request", self.request),
            redirect_stdout(io.StringIO()),
        ):
            semantic.main(args)
            self.assertEqual(self.http.return_value.request.call_count, 2)
            self.http.reset_mock()
            semantic.main([*args, "--offline-source"])
            self.http.assert_not_called()
        self.assertEqual(
            [req.args[2]["source"] for req in self.request.call_args_list], [SOURCE, SOURCE]
        )
        self.assertEqual(self.path.read_text(), raw)


class ZoteroCleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = Path(tmp.name) / "fridica-scholar-jobs" / f"scholar-{uuid4()}"
        self.bundle = self.job / "bundle"
        self.bundle.mkdir(parents=True)
        self.pdf = self.job / "input.pdf"
        shutil.copyfile(PDF, self.pdf)
        (self.job / "source.json").write_text(json.dumps(dict(SOURCE, client_version=11011)))
        shutil.copyfile(EXAMPLE / "receipt.json", self.bundle / "receipt.json")
        shutil.copytree(
            EXAMPLE / "out", self.bundle / "out", ignore=shutil.ignore_patterns(".DS_Store")
        )
        self.original = {p: p.read_bytes() for p in self.job.rglob("*") if p.is_file()}
        self.parse_id = str(uuid4())
        self.status = {
            **{k: SOURCE[k] for k in ("manager", "library", "key", "attachment_key")},
            "parse_id": self.parse_id,
            "source_sha256": hashlib.sha256(self.pdf.read_bytes()).hexdigest(),
            "manifest_sha256": json.loads((self.bundle / "receipt.json").read_bytes())[
                "manifest_sha256"
            ],
            "embedding_ready": True,
        }
        self.client = semantic.SemanticLibrary(token="content")
        self.request = self.client._request = Mock(return_value=self.status)

    def assert_retained(self):
        for path, original in self.original.items():
            self.assertEqual(path.read_bytes(), original)

    def test_wrong_paper_uuid_prevents_cleanup_and_tagging(self):
        source = dict(SOURCE, client_version=11011, paper_id=str(uuid4()), doi="10.1234/x")
        (self.job / "source.json").write_text(json.dumps(source))
        self.status.update(paper_id=str(uuid4()), doi="10.1234/x")
        with self.assertRaisesRegex(ValueError, "Unexpected Scholar"):
            self.client.cleanup(self.job, self.parse_id)
        self.assertTrue(self.pdf.is_file())
        self.assertFalse(self.job.with_suffix(".indexed.json").exists())
        self.assertFalse((self.job / "indexed.json").exists())
        self.status.update(paper_id=source["paper_id"], doi="10.1234/y")
        with self.assertRaisesRegex(ValueError, "Unexpected Scholar"):
            self.client.cleanup(self.job, self.parse_id)
        self.status.update(doi=source["doi"])
        result = self.client.cleanup(self.job, self.parse_id)
        self.assertEqual((result["paper_id"], result["doi"]), (source["paper_id"], "10.1234/x"))

    def test_pending_keeps_all_files(self):
        self.status["embedding_ready"] = False
        result = self.client.cleanup(self.job, self.parse_id)
        self.assertFalse(result["local_parse_removed"])
        self.assertFalse(result["embedding_ready"])
        self.assertFalse(self.job.with_suffix(".indexed.json").exists())
        self.assertFalse((self.job / "indexed.json").exists())
        self.request.assert_called_once_with("GET", f"content/articles/{self.parse_id}/status")
        with self.assertRaises(ValueError):
            article._verified_parse_files(self.bundle, self.pdf, self.status)
        self.assert_retained()

    def test_incomplete_or_unrelated_status_keeps_all_files(self):
        for response in (
            None,
            {},
            dict(self.status, embedding_ready=1),
            dict(self.status, embedding_eligible=0),
            dict(self.status, parse_id=str(uuid4())),
            dict(self.status, library="groups/42"),
            dict(self.status, key="OTHER123"),
            dict(self.status, attachment_key="OTHER123"),
            dict(self.status, source_sha256="0" * 64),
            dict(self.status, manifest_sha256="0" * 64),
        ):
            with self.subTest(response=response):
                self.request.return_value = response
                with self.assertRaises(ValueError):
                    self.client.cleanup(self.job, self.parse_id)
                self.assertFalse(self.job.with_suffix(".indexed.json").exists())
                self.assertFalse((self.job / "indexed.json").exists())
                self.assert_retained()

    def test_unknown_file_prevents_even_partial_cleanup(self):
        extra = self.bundle / "out/pages/notes.txt"
        extra.write_text("keep")
        with self.assertRaises(ValueError):
            self.client.cleanup(self.job, self.parse_id)
        self.assertEqual(extra.read_text(), "keep")
        self.assert_retained()

    def test_symlinked_job_and_page_are_rejected(self):
        alias = self.job.with_name(f"scholar-{uuid4()}")
        alias.symlink_to(self.job, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.client.cleanup(alias, self.parse_id)
        self.request.assert_not_called()
        page = self.bundle / "out/pages/0001.png"
        external = page.rename(self.job.parent.parent / "external.png")
        page.symlink_to(external)
        with self.assertRaises(ValueError):
            self.client.cleanup(self.job, self.parse_id)
        self.assertTrue(page.is_symlink())
        self.assert_retained()

    def test_exported_pdf_must_be_an_independent_copy(self):
        attachment = self.pdf.rename(self.job.parent.parent / "attachment.pdf")
        for link in (self.pdf.symlink_to, self.pdf.hardlink_to):
            with self.subTest(link=link.__name__):
                link(attachment)
                with self.assertRaises(ValueError):
                    self.client.cleanup(self.job, self.parse_id)
                self.assert_retained()
                self.assertFalse((self.job / "indexed.json").exists())
                self.pdf.unlink()
                self.assertEqual(attachment.read_bytes(), PDF.read_bytes())

    def test_ready_removes_only_the_verified_bundle_and_exported_pdf(self):
        other = self.job / "other.pdf"
        shutil.copyfile(PDF, other)
        result = self.client.cleanup(self.job, self.parse_id)
        self.assertTrue(result["local_parse_removed"])
        self.assertFalse(self.bundle.exists())
        self.assertFalse(self.pdf.exists())
        self.assertEqual(other.read_bytes(), self.original[self.pdf])
        self.assertEqual(PDF.read_bytes(), self.original[self.pdf])
        source = self.job / "source.json"
        self.assertEqual(source.read_bytes(), self.original[source])

    def test_pdf_replaced_during_notification_is_retained(self):
        notify = zotero.notify_indexed

        def replace_pdf(*args, **kwargs):
            notify(*args, **kwargs)
            # Even a byte-identical replacement is not the verified file.
            other = self.job / "other.pdf"
            shutil.copyfile(PDF, other)
            other.replace(self.pdf)

        with patch.object(zotero, "notify_indexed", replace_pdf), self.assertRaises(ValueError):
            self.client.cleanup(self.job, self.parse_id)
        self.assertEqual(self.pdf.read_bytes(), self.original[self.pdf])

    def test_job_replaced_by_symlink_during_notification_is_retained(self):
        notify = zotero.notify_indexed

        def replace_job(*args, **kwargs):
            notify(*args, **kwargs)
            original = self.job.rename(self.job.parent.parent / "moved")
            self.job.symlink_to(original, target_is_directory=True)

        with patch.object(zotero, "notify_indexed", replace_job), self.assertRaises(ValueError):
            self.client.cleanup(self.job, self.parse_id)
        self.assert_retained()

    def test_previous_indexed_job_requires_matching_receipt_and_export(self):
        self.bundle.rename(self.job.parent.parent / "old-bundle")
        path = self.job / "indexed.json"
        receipt = {"parse_id": self.parse_id, "source_sha256": self.status["source_sha256"]}
        for invalid in (
            None,
            dict(receipt, parse_id=str(uuid4())),
            dict(receipt, source_sha256="0" * 64),
        ):
            with self.subTest(receipt=invalid):
                if invalid:
                    path.write_text(json.dumps(invalid))
                with self.assertRaises((ValueError, FileNotFoundError)):
                    self.client.cleanup(self.job, self.parse_id)
                self.assertEqual(self.pdf.read_bytes(), self.original[self.pdf])
        path.write_text(json.dumps(receipt))
        self.pdf.write_bytes(b"modified copy")
        with self.assertRaises(ValueError):
            self.client.cleanup(self.job, self.parse_id)
        self.assertEqual(self.pdf.read_bytes(), b"modified copy")
        self.assertFalse(self.job.with_suffix(".indexed.json").exists())

    def interrupt_before_unlink(self, target):
        original = Path.unlink

        def interrupt(path, **kwargs):
            if path == target:
                raise PermissionError("locked")
            return original(path, **kwargs)

        with patch.object(Path, "unlink", interrupt), self.assertRaises(PermissionError):
            self.client.cleanup(self.job, self.parse_id)
        self.assertTrue(target.exists())
        self.assertTrue(self.pdf.exists())
        self.job.with_suffix(".indexed.json").unlink()  # Consumed by the plugin.

    def assert_cleanup_resumes(self):
        self.assertTrue(self.client.cleanup(self.job, self.parse_id)["local_parse_removed"])
        self.assertFalse(self.bundle.exists())
        self.assertFalse(self.pdf.exists())
        self.assertTrue((self.job / "indexed.json").is_file())
        self.assertFalse(self.job.with_suffix(".indexed.json").exists())

    def test_retry_after_pdf_unlink_failure_does_not_reissue_tag(self):
        self.interrupt_before_unlink(self.pdf)
        self.assertFalse(self.bundle.exists())
        self.assertEqual(self.pdf.read_bytes(), self.original[self.pdf])
        self.assert_cleanup_resumes()
        self.assert_cleanup_resumes()

    def test_retry_after_first_page_rechecks_remaining_png(self):
        import pymupdf

        # Duplicate the synthetic page to exercise partial removal within a bundle.
        with pymupdf.open(PDF) as pdf:
            pdf.fullcopy_page(0)
            pdf.save(self.pdf)
        first = self.bundle / "out/pages/0001.png"
        second = first.with_name("0002.png")
        shutil.copyfile(first, second)
        manifest = self.bundle / "out/document.json"
        doc = json.loads(manifest.read_bytes())
        page = deepcopy(doc["pages"][0])
        page["number"] = 2
        page["raster"]["path"] = "pages/0002.png"
        for index, block in enumerate(page["blocks"], 1):
            block["id"] = f"p2b{index}"
        doc["pages"].append(page)
        doc["page_count"] = 2
        doc["source_sha256"] = self.status["source_sha256"] = hashlib.sha256(
            self.pdf.read_bytes()
        ).hexdigest()
        manifest.write_text(json.dumps(doc))
        receipt = self.bundle / "receipt.json"
        digest = self.status["manifest_sha256"] = hashlib.sha256(manifest.read_bytes()).hexdigest()
        info = dict(json.loads(receipt.read_bytes()), page_count=2, manifest_sha256=digest)
        receipt.write_text(json.dumps(info))

        self.interrupt_before_unlink(second)
        self.assertFalse(first.exists())
        second.write_bytes(b"replacement")
        with self.assertRaises(ValueError):
            self.client.cleanup(self.job, self.parse_id)
        self.assertEqual(second.read_bytes(), b"replacement")
        self.assertTrue(manifest.exists())
        self.assertTrue(receipt.exists())
        self.assertTrue(self.pdf.exists())
        second.write_bytes(self.original[first])
        self.assert_cleanup_resumes()

    def test_retry_after_last_page_removed(self):
        manifest = self.bundle / "out/document.json"
        self.interrupt_before_unlink(manifest)
        self.assertFalse((self.bundle / "out/pages/0001.png").exists())
        manifest.write_bytes(self.original[manifest] + b"\n")
        with self.assertRaises(ValueError):
            self.client.cleanup(self.job, self.parse_id)
        self.assertTrue(self.pdf.exists())
        manifest.write_bytes(self.original[manifest])
        self.assert_cleanup_resumes()

    def test_retry_after_manifest_removed_rejects_unexpected_png(self):
        receipt = self.bundle / "receipt.json"
        self.interrupt_before_unlink(receipt)
        self.assertFalse((self.bundle / "out/document.json").exists())
        extra = self.bundle / "out/pages/0001.png"
        extra.write_bytes(self.original[extra])
        with self.assertRaises(ValueError):
            self.client.cleanup(self.job, self.parse_id)
        for path in (extra, receipt, self.pdf):
            self.assertEqual(path.read_bytes(), self.original[path])
        extra.unlink()
        self.assert_cleanup_resumes()

    def test_repeat_cleanup_leaves_finder_metadata_in_place(self):
        metadata = self.bundle / ".DS_Store"
        metadata.write_bytes(b"private")
        for _ in range(2):
            self.assertTrue(self.client.cleanup(self.job, self.parse_id)["local_parse_removed"])
            self.assertFalse(self.pdf.exists())
            self.assertEqual(metadata.read_bytes(), b"private")
            self.assertFalse((self.bundle / "out").exists())

    def test_failed_indexed_receipt_preserves_parse_for_retry(self):
        with (
            patch.object(zotero, "_write_json", side_effect=[None, OSError("disk full")]),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            self.client.cleanup(self.job, self.parse_id)
        self.assert_retained()
        self.assertFalse((self.job / "indexed.json").exists())
        result = self.client.cleanup(self.job, self.parse_id)
        self.assertTrue(result["local_parse_removed"])
        self.assertFalse(self.pdf.exists())
        self.assertTrue((self.job / "indexed.json").exists())

    def test_interrupted_removal_leaves_completion_receipt(self):
        original = Path.unlink

        def interrupt(path, **kwargs):
            if path.suffix == ".png":
                raise KeyboardInterrupt()
            return original(path, **kwargs)

        with patch.object(Path, "unlink", interrupt), self.assertRaises(KeyboardInterrupt):
            self.client.cleanup(self.job, self.parse_id)
        self.assertEqual(
            json.loads((self.job / "indexed.json").read_bytes())["parse_id"], self.parse_id
        )
        self.assert_retained()
        self.assertTrue(self.client.cleanup(self.job, self.parse_id)["local_parse_removed"])


class ZoteroImportTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(Path, "home", return_value=home))
        stack.enter_context(
            patch.dict(
                os.environ, {"APPDATA": str(home), "SCHOLAR_CONTENT_TOKEN": "test"}, clear=True
            )
        )
        profiles = home / ".zotero/zotero"
        if sys.platform == "darwin":
            profiles = home / "Library/Application Support/Zotero/Profiles"
        elif os.name == "nt":
            profiles = home / "Zotero/Zotero/Profiles"
        self.job = profiles / "test.default" / zotero.JOBS / f"scholar-{uuid4()}"
        self.job.mkdir(parents=True)
        self.source = dict(SOURCE, client_version=11011)
        (self.job / "source.json").write_text(json.dumps(self.source))
        shutil.copyfile(PDF, self.job / "input.pdf")
        self.bundle = self.job / "bundle"
        self.parsed = self.job.with_suffix(".parsed.json")
        self.indexed = self.job.with_suffix(".indexed.json")
        self.receipt = self.job / "indexed.json"
        self.live_check = zotero.check_source
        stack.enter_context(patch.object(zotero, "check_source"))
        self.parser = stack.enter_context(patch.object(semantic, "parse_pdf"))
        self.provider = stack.enter_context(
            patch.object(article, "_run_provider", side_effect=self.extract)
        )
        self.request = stack.enter_context(patch.object(semantic.SemanticLibrary, "_request"))

        # The exports contain the same sample PDF. Identify their isolated
        # workspaces on the main thread instead of assuming thread start order.
        self.parents = {}
        stage_pdf = article._stage_pdf

        @contextmanager
        def stage(source, output, **kwargs):
            with stage_pdf(source, output, **kwargs) as staged:
                self.parents[staged.job] = source.parent
                yield staged

        stack.enter_context(patch.object(article, "_stage_pdf", stage))

    def extract(self, job, timeout, *, cancel=None):
        self.assertEqual((job / "input.pdf").read_bytes(), PDF.read_bytes())
        shutil.copytree(EXAMPLE / "out", job / "out", dirs_exist_ok=True)
        shutil.copyfile(EXAMPLE / "receipt.json", job / "receipt.json")

    def run_import(self, *args):
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()) as output:
            semantic.main(["import", "--wait", "0", *args])
        return json.loads(output.getvalue())

    def make_batch(self, count=2):
        self.batch = self.job.with_name(f"batch-{uuid4()}.json")
        digest = hashlib.sha256(PDF.read_bytes()).hexdigest()
        self.entries = [{"job": self.job.name, "source": self.source, "sha256": digest}]
        for number in range(24, 23 + count):
            other = self.job.with_name(f"scholar-{uuid4()}")
            shutil.copytree(self.job, other)
            source = dict(self.source, key=f"PARENT{number}", attachment_key=f"ATTACH{number}")
            (other / "source.json").write_text(json.dumps(source))
            self.entries.append({"job": other.name, "source": source, "sha256": digest})
        self.write_batch(self.entries)
        return self.job.parent / self.entries[1]["job"]

    def write_batch(self, entries):
        self.batch.write_text(json.dumps({"format": "scholar.zotero-batch/1", "jobs": entries}))

    def run_batch(self, *args, exit_code=0, wait=0):
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()) as output:
            code = semantic.main(["import", "--wait", str(wait), "--batch", str(self.batch), *args])
        self.assertEqual(code, exit_code)
        return json.loads(output.getvalue())

    def partial(self, bundle, timeout=None, *, cancel=None):
        shutil.copytree(EXAMPLE / "out", bundle / "out", dirs_exist_ok=True)
        manifest = bundle / "out/document.json"
        doc = json.loads(manifest.read_bytes())
        page = doc["pages"][0]
        page.update(state="partial", issues=["math"])
        page["blocks"][3]["issues"] = ["math"]
        page["blocks"][1]["content"]["text"] = "<script>Cloud & ice</script>"
        data = json.dumps(doc).encode()
        manifest.write_bytes(data)
        receipt = {
            "status": "partial",
            "page_count": 1,
            "errors": ["page"],
            "manifest_sha256": hashlib.sha256(data).hexdigest(),
        }
        (bundle / "receipt.json").write_text(json.dumps(receipt))

    def test_review_list_combines_partial_batches_and_survives_retry(self):
        self.source["doi"] = "10.1234/clouds"
        (self.job / "source.json").write_text(json.dumps(self.source))
        other = self.make_batch()
        self.provider.side_effect = self.partial
        report = self.job.parent / "review.html"
        for entry in self.entries:
            self.batch = self.job.with_name(f"batch-{uuid4()}.json")
            self.write_batch([entry])
            self.run_batch("--allow-provider", exit_code=1)
            self.assertIn(entry["job"], report.read_text())
        self.run_batch(exit_code=1)
        html = report.read_text()
        for job in (self.job, other):
            self.assertIn(f"{job.name}/bundle/out/pages/0001.png", html)
            self.assertIn(f"{job.name}/bundle/out/document.json", html)
            self.assertIn(f"{job.name}/input.pdf", html)
            self.assertFalse((job / "indexed.json").exists())
        self.assertIn("zotero://select/library/items/PARENT23", html)
        self.assertIn("10.1234/clouds", html)
        self.assertIn("p1b4", html)
        self.assertIn("math", html)
        self.assertIn("&lt;script&gt;Cloud &amp; ice&lt;/script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertEqual(self.provider.call_count, 2)
        self.request.assert_not_called()
        self.assertFalse(list(report.parent.glob("*.indexed.json")))
        if os.name == "posix":
            self.assertEqual(report.stat().st_mode & 0o077, 0)
        report.unlink()
        self.run_batch("--dry-run", exit_code=1)
        self.assertFalse(report.exists())

    def test_shortfall_before_parsing_or_reusing_a_bundle_persists_for_offline_review(self):
        other = self.make_batch()
        article.validate_bundle(EXAMPLE, source=other / "input.pdf", destination=other / "bundle")
        parent = {
            "itemType": "journalArticle",
            "title": "Clouds <&>",
            "DOI": "10.1234/x",
            "pages": "1633–1656",
        }
        attachment = {
            "itemType": "attachment",
            "version": 11011,
            "linkMode": "imported_file",
            "contentType": "application/pdf",
            "md5": hashlib.md5(PDF.read_bytes(), usedforsecurity=False).hexdigest(),
        }
        records = []
        for entry in self.entries:
            records.extend([parent, dict(attachment, parentItem=entry["source"]["key"])])
        zotero.check_source.side_effect = self.live_check
        with patch.object(zotero, "_record", side_effect=records):
            result = self.run_batch("--allow-provider", exit_code=1)
        self.assertEqual(result["failed"], 2)
        self.provider.assert_not_called()
        self.request.assert_not_called()
        self.assert_no_completion()
        report = self.job.parent / "review.html"
        html = report.read_text()
        self.assertIn("Likely incomplete PDFs (2)", html)
        self.assertIn("Clouds &lt;&amp;&gt;", html)
        self.assertIn("Replace the PDF or correct the page range", html)
        for entry in self.entries:
            warning = self.job.parent / entry["job"] / "pdf-warning.json"
            data = json.loads(warning.read_bytes())
            self.assertEqual(data["source"], entry["source"])
            self.assertEqual(data["source_sha256"], entry["sha256"])
            self.assertIn(f"zotero://select/library/items/{entry['source']['key']}", html)
            self.assertIn(f"{entry['job']}/input.pdf", html)
            if os.name == "posix":
                self.assertEqual(warning.stat().st_mode & 0o077, 0)
        del os.environ["SCHOLAR_CONTENT_TOKEN"]
        with patch.object(zotero, "_record") as desktop, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(semantic.main(["review"]), 0)
            desktop.assert_not_called()
        rebuilt = json.loads(output.getvalue())
        self.assertEqual((rebuilt["papers"], rebuilt["pages"], rebuilt["incomplete"]), (2, 0, 2))
        self.assertEqual(report.read_text(), html)

    def test_reused_managed_bundle_rechecks_desktop_without_client_version(self):
        pdf = self.job / "input.pdf"
        article.validate_bundle(EXAMPLE, source=pdf, destination=self.bundle)
        digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
        zotero.check_source.side_effect = ValueError("Zotero PDF changed")
        for library in ("users/42", "groups/123"):
            with self.subTest(library=library):
                zotero.check_source.reset_mock()
                source = dict(SOURCE, library=library)
                (self.job / "source.json").write_text(json.dumps(source))
                with self.assertRaises(SystemExit):
                    self.run_import(str(self.job))
                zotero.check_source.assert_called_once_with(
                    source, pdf, expected_sha256=digest, require_doi=True
                )
                self.assert_no_completion()
        self.parser.assert_not_called()
        self.request.assert_not_called()

    def test_new_partial_parse_supersedes_an_old_pdf_shortfall_in_the_same_job(self):
        self.partial(self.bundle)
        receipt = self.bundle / "receipt.json"
        warning = self.job / "pdf-warning.json"
        info = {
            "source": self.source,
            "source_sha256": hashlib.sha256(PDF.read_bytes()).hexdigest(),
            "title": "Older shortfall",
            "pages": "1-24",
            "actual": 1,
            "expected": 24,
        }
        warning.write_text(json.dumps(info))
        os.utime(warning, (10, 10))
        report = self.job.parent / "review.html"
        for timestamp, newer in ((5, False), (15, True)):
            os.utime(receipt, (timestamp, timestamp))
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(semantic.main(["review"]), 0)
            result = json.loads(output.getvalue())
            self.assertEqual((result["papers"], result["invalid"]), (1, 0))
            self.assertEqual(result["pages"], int(newer))
            self.assertEqual("Older shortfall" in report.read_text(), not newer)
            self.assertEqual("p1b4" in report.read_text(), newer)
        self.assertEqual(json.loads(warning.read_bytes()), info)

    def test_report_rechecks_warning_binding_and_only_newer_indexing_clears_it(self):
        other = self.make_batch()
        self.partial(other / "bundle")
        report = self.job.parent / "review.html"
        warning = self.job / "pdf-warning.json"
        data = {
            "source": self.source,
            "source_sha256": self.entries[0]["sha256"],
            "title": "Clouds",
            "pages": "1-24",
            "actual": 1,
            "expected": 24,
        }

        def rebuild():
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(semantic.main(["review"]), 0)
            self.assertIn(other.name, report.read_text())
            return json.loads(output.getvalue())

        for changed in (
            {"source": dict(self.source, attachment_key="OTHER123")},
            {"source_sha256": "0" * 64},
            {"actual": 2},
            {"expected": 25},
            {"actual": True},
        ):
            with self.subTest(changed=changed):
                warning.write_text(json.dumps(dict(data, **changed)))
                self.assertEqual(rebuild()["invalid"], 1)
                self.assertNotIn(self.job.name, report.read_text())
        warning.write_text(json.dumps(data))
        os.utime(warning, (10, 10))
        new = self.job.with_name(f"scholar-{uuid4()}")
        new.mkdir()
        source = dict(self.source, attachment_key="OTHER123")
        (new / "source.json").write_text(json.dumps(source))
        receipt = new / "indexed.json"
        receipt.write_text(json.dumps({"parse_id": str(uuid4()), "source_sha256": "0" * 64}))
        os.utime(receipt, (5, 5))
        self.assertEqual(rebuild()["incomplete"], 1)
        self.assertIn("1 of 24 pages", report.read_text())
        os.utime(receipt, (15, 15))
        self.assertEqual(rebuild()["papers"], 1)
        self.assertNotIn(self.job.name, report.read_text())
        self.assertTrue((self.job / "input.pdf").exists())

    def test_review_ignores_a_saved_one_page_shortfall_without_altering_the_scan(self):
        folder = self.job.parent
        path = folder / "pdf-scan-groups-123-PARENT24.json"
        for actual in (19, 20):
            scan = {
                "format": "scholar.pdf-scan/1",
                "library": "groups/123",
                "key": "PARENT24",
                "title": "Earlier scan",
                "warnings": [{"kind": "short", "actual": actual, "expected": 21}],
            }
            path.write_text(json.dumps(scan))
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(semantic.main(["review"]), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(result["invalid"], 0)
            self.assertEqual(result.get("scan_warnings", 0), int(actual == 19))
            html = (folder / "review.html").read_text()
            self.assertEqual("PDF scan warnings" in html, actual == 19)
            self.assertEqual("Earlier scan" in html, actual == 19)
            self.assertEqual(json.loads(path.read_bytes()), scan)

    def test_saved_pdf_scans_survive_import_and_clear_per_item_on_rescan(self):
        folder = self.job.parent
        report = folder / "review.html"
        group = folder / "pdf-scan-groups-123-PARENT24.json"
        scan = {
            "format": "scholar.pdf-scan/1",
            "library": "groups/123",
            "key": "PARENT24",
            "title": "<script>Haze & wind</script>",
            "warnings": [
                {"kind": "short", "actual": 20, "expected": 21},
                {"kind": "multiple", "actual": 2},
            ],
        }
        group.write_text(json.dumps(scan))
        with redirect_stderr(io.StringIO()), semantic._refresh_review(folder):
            pass
        self.assertIn("PDF scan warnings (1 paper)", report.read_text())

        # Another preview and an unrelated import must keep the skipped group's findings.
        personal = folder / "pdf-scan-users-42-PARENT25.json"
        second = dict(
            scan,
            library="users/42",
            key="PARENT25",
            title="Unmatched paper",
            warnings=[
                {"kind": "incomplete", "actual": 2, "expected": 24},
                {"kind": "mismatch"},
                {"kind": "no-text"},
                {"kind": "unreadable"},
                {"kind": "range", "first": 6, "total": 28},
            ],
        )
        personal.write_text(json.dumps(second))
        self.partial(self.bundle)
        with self.assertRaises(SystemExit):
            self.run_import(str(self.job))
        html = report.read_text()
        self.assertIn("PDF scan warnings (2 papers)", html)
        self.assertIn("zotero://select/groups/123/items/PARENT24", html)
        self.assertIn("zotero://select/library/items/PARENT25", html)
        self.assertIn("&lt;script&gt;Haze &amp; wind&lt;/script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertNotIn("Zotero suggests 21", html)
        self.assertIn("2 local PDF attachments", html)
        self.assertIn("2 PDF pages available from the match. Zotero suggests 24", html)
        self.assertIn("likely incomplete", html)
        self.assertIn("did not match", html)
        self.assertIn("No searchable text", html)
        self.assertIn("Uncertain article boundaries near PDF page 6 of 28", html)
        self.assertIn("attach a single-paper PDF", html)
        self.assertIn("could not read", html)
        self.assertIn("Partial parses", html)
        self.assertIn(f"{self.job.name}/bundle/out/pages/0001.png", html)

        del os.environ["SCHOLAR_CONTENT_TOKEN"]
        for path, info, remaining in ((group, scan, 1), (personal, second, 0)):
            path.write_text(json.dumps(dict(info, warnings=[])))
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(semantic.main(["review"]), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(result.get("scan_warnings", 0), remaining)
            self.assertEqual((result["papers"], result["pages"], result["invalid"]), (1, 1, 0))
            self.assertNotIn(info["key"], report.read_text())
            self.assertEqual("Unmatched paper" in report.read_text(), bool(remaining))
        self.assertNotIn("PDF scan warnings", report.read_text())
        self.request.assert_not_called()
        self.provider.assert_not_called()
        self.assert_no_completion()

    def test_scan_report_skips_unsafe_records_and_preserves_user_files(self):
        folder = self.job.parent
        report = folder / "review.html"
        report.write_text("My review notes")
        notes = folder / "pdf-scan-users-42-PARENT23.json"
        notes.write_text("Personal notes")
        info = {
            "format": "scholar.pdf-scan/1",
            "library": "users/42",
            "key": "PARENT24",
            "title": "Untrusted scan",
            "warnings": [{"kind": "mismatch"}],
        }
        external = folder.parent / "external.json"
        external.write_text(json.dumps(info))
        (folder / "pdf-scan-users-42-PARENT24.json").symlink_to(external)
        (folder / "pdf-scan-users-42-PARENT25.json").write_text(json.dumps(info))
        bad_count = dict(info, key="PARENT26", warnings=[{"kind": "multiple", "actual": True}])
        (folder / "pdf-scan-users-42-PARENT26.json").write_text(json.dumps(bad_count))
        good = dict(info, key="PARENT27", title="Valid warning")
        (folder / "pdf-scan-users-42-PARENT27.json").write_text(json.dumps(good))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            semantic.main(["review"])
        self.assertEqual(report.read_text(), "My review notes")
        report.rename(folder / "notes.html")
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(semantic.main(["review"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual((result["invalid"], result["scan_warnings"]), (4, 1))
        self.assertIn("Valid warning", report.read_text())
        self.assertNotIn("Untrusted scan", report.read_text())
        self.assertEqual(notes.read_text(), "Personal notes")
        self.assertEqual(json.loads(external.read_bytes()), info)

    def complete_retry(
        self, *, source=None, reference=False, changed_pdf=False, stamp=20, label=None
    ):
        job = self.job.with_name(f"scholar-{uuid4()}")
        job.mkdir()
        (job / "source.json").write_text(json.dumps(source or self.source))
        pdf = job / "input.pdf"
        shutil.copyfile(PDF, pdf)
        bundle = job / "bundle"
        doc = article.validate_bundle(EXAMPLE, source=pdf, destination=bundle)
        if changed_pdf:
            pdf.write_bytes(pdf.read_bytes() + b"\n")
            doc["source_sha256"] = hashlib.sha256(pdf.read_bytes()).hexdigest()
        if reference:
            doc["pages"][0]["blocks"][6]["method"] = "manual"
            doc["pages"][0]["blocks"][6]["content"].update(
                role="reference", text="Author, 1993. M[damaged reference]des."
            )
        if label is not None:
            doc["pages"][0]["blocks"][4]["content"]["labels"][0] = label
        raw = json.dumps(doc).encode()
        (bundle / "out/document.json").write_bytes(raw)
        path = bundle / "receipt.json"
        receipt = json.loads(path.read_bytes())
        receipt["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
        path.write_text(json.dumps(receipt))
        os.utime(path, (stamp, stamp))
        return job

    def rebuild_review(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(semantic.main(["review"]), 0)
        return json.loads(output.getvalue()), (self.job.parent / "review.html").read_text()

    def test_verified_repair_waits_for_matching_indexed_receipt(self):
        self.partial(self.bundle)
        os.utime(self.bundle / "receipt.json", (10, 10))
        info = {
            "title": "Verified title <clouds>",
            "doi": "10.1234/clouds",
            "source": self.source,
            "source_sha256": hashlib.sha256(PDF.read_bytes()).hexdigest(),
        }
        (self.job / "review-metadata.json").write_text(json.dumps(info))
        new = self.complete_retry(source=dict(self.source, client_version=11012), reference=True)
        result, html = self.rebuild_review()
        self.assertEqual((result["papers"], result["pages"], result["invalid"]), (0, 0, 0))
        self.assertEqual(result["awaiting_index"], 1)
        self.assertIn("Repaired · awaiting indexing (1)", html)
        self.assertIn("Verified title &lt;clouds&gt;", html)
        self.assertIn(info["doi"], html)
        self.assertIn(f"{new.name}/bundle/out/document.json", html)
        self.assertIn(f'href="{new.name}/"', html)
        self.assertIn("zotero://select/library/items/PARENT23", html)
        self.assertIn("[damaged reference]", html)
        self.assertNotIn("p1b4", html)
        self.assertFalse((new / "indexed.json").exists())
        indexed = self.job.with_name(f"scholar-{uuid4()}")
        indexed.mkdir()
        shutil.copyfile(self.job / "source.json", indexed / "source.json")
        for digest, count in (("0" * 64, 1), (info["source_sha256"], 0)):
            notice = {"parse_id": str(uuid4()), "source_sha256": digest}
            (indexed / "indexed.json").write_text(json.dumps(notice))
            result, html = self.rebuild_review()
            self.assertEqual(result.get("awaiting_index", 0), count)
            self.assertEqual(new.name in html, bool(count))
            self.assertNotIn("p1b4", html)
        self.assertTrue((self.bundle / "out/document.json").is_file())
        self.request.assert_not_called()
        self.provider.assert_not_called()

    def test_unreadable_figure_cannot_clear_a_partial_with_a_complete_receipt(self):
        self.partial(self.bundle)
        os.utime(self.bundle / "receipt.json", (10, 10))
        for label in ("[unreadable]", "[damaged reference]"):
            job = self.complete_retry(label=label)
            with self.assertRaisesRegex(article.ArticleError, "Unresolved content"):
                article.validate_bundle(job / "bundle")
        result, html = self.rebuild_review()
        self.assertEqual((result["papers"], result["pages"], result["invalid"]), (1, 1, 2))
        self.assertNotIn("awaiting_index", result)
        self.assertIn("p1b4", html)

    def test_older_unrelated_or_unverified_repairs_cannot_hide_a_partial(self):
        self.partial(self.bundle)
        os.utime(self.bundle / "receipt.json", (10, 10))
        self.complete_retry(stamp=5)
        self.complete_retry(stamp=10)
        self.complete_retry(changed_pdf=True)
        for key, value in (
            ("library", "groups/42"),
            ("key", "PARENT24"),
            ("attachment_key", "ATTACH24"),
        ):
            self.complete_retry(source=dict(self.source, **{key: value}))
        damaged = self.complete_retry()
        (damaged / "bundle/out/document.json").write_text("{}")
        linked = self.complete_retry()
        (linked / "input.pdf").unlink()
        (linked / "input.pdf").symlink_to(PDF)
        result, html = self.rebuild_review()
        self.assertEqual((result["papers"], result["pages"], result["invalid"]), (1, 1, 2))
        self.assertNotIn("awaiting_index", result)
        self.assertIn(f"{self.job.name}/bundle/out/document.json", html)
        self.assertIn("p1b4", html)
        self.assertNotIn("Repaired · awaiting indexing", html)
        self.assertNotIn(damaged.name, html)
        self.assertNotIn(linked.name, html)

    def test_single_partial_clears_only_after_matching_reexport_is_indexed(self):
        self.partial(self.bundle)
        report = self.job.parent / "review.html"
        with self.assertRaises(SystemExit):
            self.run_import(str(self.job))
        self.assertIn(self.job.name, report.read_text())
        self.request.assert_not_called()
        self.assert_no_completion()
        new = self.job.with_name(f"scholar-{uuid4()}")
        new.mkdir()
        shutil.copyfile(self.job / "source.json", new / "source.json")
        receipt = {"parse_id": str(uuid4()), "source_sha256": "0" * 64}
        (new / "indexed.json").write_text(json.dumps(receipt))
        with self.assertRaises(SystemExit):
            self.run_import(str(self.job))
        self.assertIn(self.job.name, report.read_text())
        (new / "indexed.json").unlink()
        shutil.copyfile(PDF, new / "input.pdf")
        article.validate_bundle(EXAMPLE, source=PDF, destination=new / "bundle")
        self.request.return_value = dict(
            self.source,
            parse_id=receipt["parse_id"],
            embedding_ready=True,
            source_sha256=hashlib.sha256(PDF.read_bytes()).hexdigest(),
            manifest_sha256=json.loads((EXAMPLE / "receipt.json").read_bytes())["manifest_sha256"],
        )
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(
                semantic.main(["cleanup", str(new), "--parse-id", receipt["parse_id"]]), 0
            )
        self.assertNotIn(self.job.name, report.read_text())
        self.assertTrue((self.bundle / "out/document.json").is_file())
        self.assertTrue((self.job / "input.pdf").is_file())

    def test_review_rebuild_is_offline_and_ignores_damaged_exports_and_stale_metadata(self):
        other = self.make_batch()
        self.partial(self.bundle)
        self.partial(other / "bundle")
        (other / "input.pdf").unlink()
        (other / "input.pdf").symlink_to(PDF)
        del os.environ["SCHOLAR_CONTENT_TOKEN"]
        info = {
            "source": self.source,
            "title": "Verified title",
            "doi": "10.1234/clouds",
            "source_sha256": self.entries[0]["sha256"],
        }
        report = self.job.parent / "review.html"
        with patch.object(zotero, "_record") as desktop:
            for args, matches in [([], True), ([str(report.parent)], False)]:
                (self.job / "review-metadata.json").write_text(json.dumps(info))
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(semantic.main(["review", *args]), 0)
                result = json.loads(output.getvalue())
                self.assertEqual((result["papers"], result["pages"], result["invalid"]), (1, 1, 1))
                html = report.read_text()
                self.assertNotIn(other.name, html)
                self.assertEqual("Verified title" in html, matches)
                self.assertEqual("10.1234/clouds" in html, matches)
                info["source_sha256"] = "0" * 64
            desktop.assert_not_called()
        self.provider.assert_not_called()
        self.request.assert_not_called()

    def test_review_uses_latest_partial_and_preserves_report_without_pdf_support(self):
        self.source["library"] = "groups/123"
        (self.job / "source.json").write_text(json.dumps(self.source))
        self.partial(self.bundle)
        new = self.job.with_name(f"scholar-{uuid4()}")
        shutil.copytree(self.job, new)
        os.utime(self.bundle / "receipt.json", (1, 1))
        report = self.job.parent / "review.html"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(semantic.main(["review"]), 0)
        saved = report.read_bytes()
        self.assertIn(b"zotero://select/groups/123/items/PARENT23", saved)
        self.assertIn(new.name.encode(), saved)
        self.assertNotIn(self.job.name.encode(), saved)
        with (
            patch.dict(sys.modules, {"jsonschema": None}),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as error,
        ):
            semantic.main(["review"])
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(report.read_bytes(), saved)

    def test_review_write_failure_preserves_original_file_and_batch_result(self):
        report = self.job.parent / "review.html"
        report.write_text("Personal notes")
        self.make_batch()
        self.provider.side_effect = self.partial
        result = self.run_batch("--allow-provider", exit_code=1)
        self.assertEqual(result["failed"], 2)
        self.assertIn("saved for review", result["jobs"][0]["error"])
        self.assertEqual(report.read_text(), "Personal notes")
        self.request.assert_not_called()

    def test_review_links_failed_page_to_pdf_without_missing_raster(self):
        import pymupdf

        self.partial(self.bundle)
        pdf = self.job / "input.pdf"
        with pymupdf.open(PDF) as original:
            original.fullcopy_page(0)
            original.save(pdf)
        manifest = self.bundle / "out/document.json"
        doc = json.loads(manifest.read_bytes())
        doc.update(page_count=2, source_sha256=hashlib.sha256(pdf.read_bytes()).hexdigest())
        doc["pages"].append(
            {
                "number": 2,
                "state": "failed",
                "width_pt": None,
                "height_pt": None,
                "raster": None,
                "blocks": [],
                "issues": ["tool"],
            }
        )
        manifest.write_text(json.dumps(doc))
        receipt = self.bundle / "receipt.json"
        info = json.loads(receipt.read_bytes())
        info.update(page_count=2, manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest())
        receipt.write_text(json.dumps(info))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(semantic.main(["review"]), 0)
        html = (self.job.parent / "review.html").read_text()
        self.assertIn("input.pdf#page=2", html)
        self.assertNotIn("0002.png", html)

    def test_dry_run_checks_only_manifest_jobs_without_credentials_or_provider(self):
        self.make_batch()
        unrelated = self.job.with_name(f"scholar-{uuid4()}")
        shutil.copytree(self.job, unrelated)
        del os.environ["SCHOLAR_CONTENT_TOKEN"]
        result = self.run_batch("--dry-run")
        self.assertEqual((result["total"], result["ready"]), (2, 2))
        self.assertEqual([row["job"] for row in result["jobs"]], [e["job"] for e in self.entries])
        (self.job / "input.pdf").write_bytes(b"changed")
        result = self.run_batch("--dry-run", exit_code=1)
        self.assertEqual((result["failed"], result["ready"]), (1, 1))
        zotero.check_source.assert_not_called()
        self.provider.assert_not_called()
        self.request.assert_not_called()
        self.assert_no_completion()

    def test_batch_rejects_invalid_manifests_before_processing_first_job(self):
        other = self.make_batch()
        first, second = self.entries
        for changes in (
            {"job": "../" + other.name},
            {"job": str(other)},
            {"job": first["job"]},
            {"source": dict(second["source"], key=self.source["key"])},
            {"source": dict(second["source"], key="invalid\nkey")},
            {"source": dict(second["source"], library="users/..")},
            {"source": dict(second["source"], doi="10.48550/arxiv.invalid")},
            {"source": dict(second["source"], paper_id="invalid")},
            {"source": "source.json"},
            {"sha256": "bad"},
        ):
            with self.subTest(changes=changes), self.assertRaises(SystemExit):
                self.write_batch([first, {**second, **changes}])
                self.run_batch("--allow-provider")
        self.write_batch(self.entries)
        with self.assertRaises(SystemExit):
            self.run_batch(str(self.job))
        with self.assertRaises(SystemExit):
            self.run_import("--dry-run")
        original = self.batch.rename(self.batch.with_suffix(".saved"))
        self.batch.symlink_to(original)
        with self.assertRaises(SystemExit):
            self.run_batch("--allow-provider")
        self.provider.assert_not_called()
        self.request.assert_not_called()

    def test_batch_refuses_missing_consent_changed_bindings_and_linked_pdfs(self):
        other = self.make_batch()
        self.assertEqual(self.run_batch(exit_code=1)["failed"], 2)
        (self.job / "source.json").write_text(json.dumps(dict(self.source, version=1)))
        (other / "input.pdf").write_bytes(PDF.read_bytes() + b"\n")
        self.assertEqual(self.run_batch("--allow-provider", exit_code=1)["failed"], 2)
        (other / "input.pdf").unlink()
        (other / "input.pdf").symlink_to(PDF)
        self.assertEqual(self.run_batch("--allow-provider", exit_code=1)["failed"], 2)
        self.provider.assert_not_called()
        self.request.assert_not_called()

    def test_local_batch_dry_run_checks_receipts_and_rejects_job_symlinks(self):
        other = self.make_batch()
        for entry in self.entries:
            entry["source"]["library"] = "local/ABCDEF"
            path = self.job.parent / entry["job"] / "source.json"
            path.write_text(json.dumps(entry["source"]))
        self.write_batch(self.entries)
        self.receipt.write_text(json.dumps({"parse_id": str(uuid4()), "source_sha256": "0" * 64}))
        result = self.run_batch("--dry-run", exit_code=1)
        self.assertEqual((result["failed"], result["ready"]), (1, 1))
        saved = other.rename(other.with_suffix(".saved"))
        other.symlink_to(saved, target_is_directory=True)
        with self.assertRaises(SystemExit):
            self.run_batch("--allow-provider")
        self.provider.assert_not_called()
        self.request.assert_not_called()

    def test_batch_rechecks_pdf_bytes_after_desktop_check_before_codex(self):
        self.make_batch()
        self.write_batch(self.entries[:1])

        def replace_pdf(source, pdf, *, expected_sha256, require_doi):
            self.assertTrue(require_doi)
            self.assertEqual(expected_sha256, self.entries[0]["sha256"])
            pdf.write_bytes(PDF.read_bytes() + b"\n")

        zotero.check_source.side_effect = replace_pdf
        result = self.run_batch("--allow-provider", exit_code=1)
        self.assertEqual(result["failed"], 1)
        self.assertIn("approved batch", result["jobs"][0]["error"])
        self.provider.assert_not_called()
        self.request.assert_not_called()
        self.assertFalse(self.bundle.exists())

    def test_batch_rechecks_a_changed_binding_after_background_extraction(self):
        self.make_batch()
        self.write_batch(self.entries[:1])

        def change_source(job, timeout, *, cancel):
            self.extract(job, timeout)
            (self.job / "source.json").write_text(json.dumps(dict(self.source, key="OTHER123")))

        self.provider.side_effect = change_source
        result = self.run_batch("--allow-provider", exit_code=1)
        self.assertEqual(result["failed"], 1)
        self.assertIn("changed", result["jobs"][0]["error"])
        self.request.assert_not_called()
        self.assert_no_completion()
        self.assertEqual((self.job / "input.pdf").read_bytes(), PDF.read_bytes())

    def test_batch_rechecks_reused_bundle_digest_before_upload(self):
        self.make_batch()
        self.write_batch(self.entries[:1])
        article.validate_bundle(EXAMPLE, source=PDF, destination=self.bundle)

        def changed_bundle(*args, **kwargs):
            doc = article.validate_bundle(*args, **kwargs)
            return dict(doc, source_sha256="0" * 64)

        with patch.object(semantic, "validate_bundle", side_effect=changed_bundle) as validate:
            self.assertEqual(self.run_batch(exit_code=1)["failed"], 1)
            validate.assert_called_once()
        self.provider.assert_not_called()
        self.request.assert_not_called()
        self.assertTrue(self.bundle.exists())

    def test_batch_resumes_interrupted_cleanup_from_receipt_without_reupload(self):
        self.make_batch()
        self.write_batch(self.entries[:1])
        pdf = self.job / "input.pdf"
        article.validate_bundle(EXAMPLE, source=pdf, destination=self.bundle)
        parse_id = str(uuid4())
        receipt = {"parse_id": parse_id, "source_sha256": self.entries[0]["sha256"]}
        self.receipt.write_text(json.dumps(receipt))
        (self.bundle / "out/pages/0001.png").unlink()
        self.assertEqual(self.run_batch("--dry-run")["skipped"], 1)
        self.request.assert_not_called()
        self.assertTrue(pdf.exists())
        self.assertTrue(self.bundle.exists())

        manifest = json.loads((EXAMPLE / "receipt.json").read_bytes())["manifest_sha256"]
        status = dict(self.source, **receipt, embedding_ready=False, manifest_sha256=manifest)
        self.request.side_effect = [status, dict(status, embedding_ready=True)]
        self.assertEqual(self.run_batch()["pending"], 1)
        self.assertTrue(pdf.exists())
        self.assertEqual(self.run_batch()["indexed"], 1)
        self.assertFalse(pdf.exists())
        self.assertFalse(self.bundle.exists())
        self.assertEqual(self.run_batch()["skipped"], 1)
        self.assertEqual(
            self.request.call_args_list, [call("GET", f"content/articles/{parse_id}/status")] * 2
        )
        self.provider.assert_not_called()
        self.assertFalse(self.indexed.exists())

    def test_batch_can_limit_parser_concurrency(self):
        self.make_batch(count=3)
        workers = set()

        def stop(job, timeout, *, cancel):
            workers.add(current_thread())
            raise article.ArticleError("stop before upload")

        self.provider.side_effect = stop
        result = self.run_batch("--allow-provider", "--parsers", "1", exit_code=1)
        self.assertEqual(len(result["jobs"]), 3)
        self.assertEqual(self.provider.call_count, 3)
        self.assertEqual(len(workers), 1)
        for value in ("0", "5"):
            with self.assertRaises(SystemExit):
                self.run_batch("--parsers", value, "--dry-run")
        with self.assertRaises(SystemExit):
            self.run_import("--parsers", "1", str(self.job))

    def test_four_parsers_refill_the_free_slot_before_the_slow_first_job_finishes(self):
        second = self.make_batch(count=5)
        fifth = self.job.parent / self.entries[4]["job"]
        first_four = Barrier(4, timeout=5)
        fifth_started = Event()
        workers = set()

        def parse(job, timeout, *, cancel):
            self.assertIsNot(current_thread(), main_thread())
            workers.add(current_thread())
            parent = self.parents[job]
            if parent == fifth:
                self.assertTrue((second / "bundle/receipt.json").is_file())
                fifth_started.set()
            else:
                first_four.wait()
                # Only the second job can free a slot for the fifth.
                if parent != second:
                    self.assertTrue(fifth_started.wait(timeout=5))
                if parent == self.job:
                    raise article.ArticleError("failed extraction")
            self.extract(job, timeout)

        ids = {entry["source"]["key"]: str(uuid4()) for entry in self.entries}
        sources = {ids[e["source"]["key"]]: e["source"] for e in self.entries}

        def request(method, endpoint, data=None):
            if method == "POST":
                self.assertIs(current_thread(), main_thread())
                return {"ready": True, "id": ids[data["source"]["key"]]}
            parse_id = endpoint.split("/")[-2]
            return dict(sources[parse_id], parse_id=parse_id, embedding_ready=False)

        self.provider.side_effect = parse
        self.request.side_effect = request
        result = self.run_batch("--allow-provider", exit_code=1)
        self.assertEqual(len(workers), 4)
        self.assertEqual(len(self.parents), 5)
        self.assertTrue(all(not job.exists() for job in self.parents))
        self.assertEqual([row["key"] for row in result["jobs"]], list(ids))
        self.assertEqual(
            [row["status"] for row in result["jobs"]], ["failed"] + ["pending"] * 4
        )
        self.assertIn("failed extraction", result["jobs"][0]["error"])
        self.assertEqual([r["parse_id"] for r in result["jobs"][1:]], list(ids.values())[1:])
        self.assert_no_completion()

    @unittest.skipUnless(os.name == "posix", "requires POSIX signals")
    def test_batch_restores_termination_handlers_and_respects_ignored_signals(self):
        handlers = {signal.SIGTERM: signal.SIG_DFL, signal.SIGHUP: signal.SIG_IGN}
        with (
            patch.object(signal, "getsignal", side_effect=handlers.get),
            patch.object(signal, "signal", side_effect=handlers.__setitem__),
            self.assertRaises(SystemExit) as stopped,
            semantic._batch_signals(),
        ):
            self.assertEqual(handlers[signal.SIGHUP], signal.SIG_IGN)
            handlers[signal.SIGTERM](signal.SIGTERM, None)
        self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(handlers[signal.SIGTERM], signal.SIG_DFL)

    def test_batch_interrupt_stops_all_parsers_before_releasing_their_workspaces(self):
        self.make_batch(count=5)
        first_four = Barrier(4, timeout=5)
        stopped = set()

        def parse(job, timeout, *, cancel):
            first_four.wait()
            if self.parents[job] == self.job:
                raise KeyboardInterrupt
            if cancel.wait(timeout=5) and (job / "input.pdf").exists():
                stopped.add(self.parents[job].name)

        self.provider.side_effect = parse
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()) as output:
            code = semantic.main(["import", "--batch", str(self.batch), "--allow-provider"])
        self.assertEqual(code, 130)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(stopped, {entry["job"] for entry in self.entries[1:4]})
        self.assertEqual(self.provider.call_count, 4)
        self.assertEqual(len(self.parents), 4)
        self.assertTrue(all(not job.exists() for job in self.parents))
        self.request.assert_not_called()
        for entry in self.entries:
            source = self.job.parent / entry["job"]
            self.assertEqual((source / "input.pdf").read_bytes(), PDF.read_bytes())
            self.assertFalse((source / "bundle").exists())

    def test_batch_parses_during_embedding_and_reports_jobs_in_manifest_order(self):
        other = self.make_batch()
        first_waiting, second_finished = Event(), Event()
        ids = [str(uuid4()), str(uuid4())]
        manifest = json.loads((EXAMPLE / "receipt.json").read_bytes())["manifest_sha256"]
        completed = []
        cleanup = semantic._cleanup_indexed
        inspect_pdf = article._pdf

        def check_thread(data):
            self.assertIs(current_thread(), main_thread())
            return inspect_pdf(data)

        def parse(job, timeout, *, cancel=None):
            if self.parents[job] == other:
                self.assertTrue(first_waiting.wait(timeout=5))
                self.assert_no_completion()
            self.extract(job, timeout)

        def request(method, endpoint, data=None):
            if method == "POST":
                index = 0 if data["source"]["key"] == self.source["key"] else 1
                return {"ready": True, "id": ids[index]}
            self.assertEqual(method, "GET")
            index = ids.index(endpoint.split("/")[-2])
            if index == 0:
                first_waiting.set()
                self.assertTrue(second_finished.wait(timeout=5))
            return dict(
                self.entries[index]["source"],
                parse_id=ids[index],
                source_sha256=self.entries[index]["sha256"],
                manifest_sha256=manifest,
                embedding_ready=True,
            )

        def finish(job, source, status):
            cleanup(job, source, status)
            completed.append(status["parse_id"])
            if job == other:
                second_finished.set()

        self.provider.side_effect = parse
        self.request.side_effect = request
        with (
            patch.object(semantic, "_cleanup_indexed", finish),
            patch.object(article, "_pdf", check_thread),
        ):
            result = self.run_batch("--allow-provider", wait=10)
        self.assertEqual(completed, ids[::-1])
        self.assertEqual([row["parse_id"] for row in result["jobs"]], ids)
        self.assertEqual(result["indexed"], 2)
        for job, parse_id in zip((self.job, other), ids):
            self.assertEqual(json.loads((job / "indexed.json").read_bytes())["parse_id"], parse_id)
            self.assertFalse((job / "input.pdf").exists())

    def test_batch_skips_missing_dois_before_parse_and_at_server_without_waiting(self):
        other = self.make_batch()
        article.validate_bundle(EXAMPLE, source=other / "input.pdf", destination=other / "bundle")
        zotero.check_source.side_effect = [zotero.MissingDOI(), None]
        parse_id, paper_id = str(uuid4()), str(uuid4())
        status = dict(
            self.entries[1]["source"],
            parse_id=parse_id,
            paper_id=paper_id,
            doi=None,
            embedding_ready=False,
            embedding_eligible=False,
        )
        self.request.side_effect = [{"ready": True, "id": parse_id}, status]
        result = self.run_batch("--allow-provider", wait=10)
        self.assertEqual((result["skipped"], result["pending"], result["failed"]), (2, 0, 0))
        self.assertEqual([r["reason"] for r in result["jobs"]], ["missing_publication_doi"] * 2)
        self.assertEqual(result["jobs"][1]["paper_id"], paper_id)
        self.assertIsNone(result["jobs"][1]["doi"])
        self.assertEqual(self.request.call_count, 2)
        self.assertTrue(all(c.kwargs["require_doi"] for c in zotero.check_source.call_args_list))
        self.provider.assert_not_called()
        for job in (self.job, other):
            self.assertTrue((job / "input.pdf").is_file())
            self.assertFalse((job / "indexed.json").exists())
            self.assertFalse(job.with_suffix(".indexed.json").exists())

    def test_batch_status_failure_does_not_discard_failed_or_pending_jobs(self):
        other = self.make_batch()
        ids = [str(uuid4()), str(uuid4())]

        def request(method, endpoint, data=None):
            if method == "POST":
                index = 0 if data["source"]["key"] == self.source["key"] else 1
                return {"ready": True, "id": ids[index]}
            if endpoint == f"content/articles/{ids[0]}/status":
                raise OSError("status unavailable")
            self.assertEqual(endpoint, f"content/articles/{ids[1]}/status")
            return dict(self.entries[1]["source"], parse_id=ids[1], embedding_ready=False)

        self.request.side_effect = request
        result = self.run_batch("--allow-provider", exit_code=1)
        self.assertEqual([row["status"] for row in result["jobs"]], ["failed", "pending"])
        self.assertIn("status unavailable", result["jobs"][0]["error"])
        self.assertEqual((result["failed"], result["pending"]), (1, 1))
        for job in (self.job, other):
            self.assertTrue((job / "bundle" / "receipt.json").is_file())
            self.assertEqual((job / "input.pdf").read_bytes(), PDF.read_bytes())
            self.assertFalse((job / "indexed.json").exists())
            self.assertFalse(job.with_suffix(".indexed.json").exists())

    def test_batch_stops_at_a_provider_outage_and_the_next_run_continues(self):
        other = self.make_batch(6)
        article.validate_bundle(EXAMPLE, source=other / "input.pdf", destination=other / "bundle")
        outage = article.ProviderUnavailable("Claude is unavailable: You've hit your limit")
        self.provider.side_effect = outage
        parse_id = str(uuid4())
        manifest = json.loads((EXAMPLE / "receipt.json").read_bytes())["manifest_sha256"]
        status = dict(
            self.entries[1]["source"],
            parse_id=parse_id,
            source_sha256=self.entries[1]["sha256"],
            manifest_sha256=manifest,
            embedding_ready=False,
        )
        self.request.side_effect = [{"ready": True, "id": parse_id}, status]
        result = self.run_batch("--allow-provider", exit_code=1)
        self.assertEqual(result["stopped"], str(outage))
        # A saved parse still uploads. No further paper goes to the provider.
        self.assertEqual(
            [row["status"] for row in result["jobs"]], ["skipped", "pending", *["skipped"] * 4]
        )
        self.assertEqual((result["failed"], result["skipped"], result["total"]), (0, 5, 6))
        waiting = [row for row in result["jobs"] if row["status"] == "skipped"]
        self.assertEqual({row["reason"] for row in waiting}, {"provider_unavailable"})
        self.assertFalse(any("error" in row for row in result["jobs"]))
        self.assertEqual(self.provider.call_count, semantic._PARSER_SLOTS)
        (snapshot,) = self.job.parent.glob("progress-*.json")
        saved = json.loads(snapshot.read_text())
        self.assertEqual(saved["state"], "interrupted")
        self.assertEqual(saved["counts"]["failed"], 0)
        for entry in self.entries:
            self.assertTrue((self.job.parent / entry["job"] / "input.pdf").exists())
        self.provider.reset_mock(side_effect=True)
        self.provider.side_effect = self.extract
        self.request.side_effect = RuntimeError("offline")
        result = self.run_batch("--allow-provider", exit_code=1)
        self.assertNotIn("stopped", result)
        # Only the papers left out go to the provider. Their parses are saved for upload.
        self.assertEqual(self.provider.call_count, 5)
        self.assertEqual(result["skipped"], 0)

    def test_batch_stops_when_the_provider_gives_up_on_papers_in_a_row(self):
        self.make_batch(6)
        self.provider.side_effect = article.ProviderFailure("Codex PDF extraction failed")
        with patch.object(semantic, "_OUTAGE_STREAK", 3):
            result = self.run_batch("--allow-provider", exit_code=1)
        self.assertEqual(result["stopped"], "Codex gave up on 3 papers in a row")
        self.assertEqual(result["failed"] + result["skipped"], 6)
        self.assertGreaterEqual(result["failed"], 3)
        self.assertLess(self.provider.call_count, 6)
        self.provider.reset_mock()
        self.provider.side_effect = ValueError("bad paper")
        with patch.object(semantic, "_OUTAGE_STREAK", 3):
            result = self.run_batch("--allow-provider", exit_code=1)
        self.assertNotIn("stopped", result)
        self.assertEqual((result["failed"], self.provider.call_count), (6, 6))

    def test_batch_continues_after_failure_reuses_pending_bundle_and_skips_indexed(self):
        other = self.make_batch()
        digest = self.entries[0]["sha256"]
        manifest = json.loads((EXAMPLE / "receipt.json").read_bytes())["manifest_sha256"]

        def parse(job, timeout, *, cancel=None):
            if self.parents[job] == self.job:
                raise ValueError("failed extraction")
            self.extract(job, timeout)

        self.provider.side_effect = parse
        parse_id = str(uuid4())
        upload = {"ready": True, "id": parse_id}
        status = dict(
            self.entries[1]["source"],
            parse_id=parse_id,
            source_sha256=digest,
            manifest_sha256=manifest,
            embedding_ready=False,
        )
        self.request.side_effect = [upload, status, upload, dict(status, embedding_ready=True)]
        result = self.run_batch("--allow-provider", exit_code=1)
        self.assertEqual([row["status"] for row in result["jobs"]], ["failed", "pending"])
        self.assertIn("failed extraction", result["jobs"][0]["error"])
        self.assertTrue((other / "bundle").exists())
        result = self.run_batch(exit_code=1)
        self.assertEqual((result["failed"], result["indexed"]), (1, 1))
        self.assertFalse((other / "input.pdf").exists())
        self.assertTrue(other.with_suffix(".indexed.json").exists())
        result = self.run_batch("--dry-run")
        self.assertEqual((result["ready"], result["skipped"]), (1, 1))
        receipt = other / "indexed.json"
        receipt.write_text(json.dumps({"parse_id": parse_id, "source_sha256": "0" * 64}))
        result = self.run_batch("--dry-run", exit_code=1)
        self.assertEqual((result["failed"], result["skipped"]), (1, 0))
        self.assertEqual(self.provider.call_count, 2)
        self.assertTrue((self.job / "input.pdf").is_file())
        self.assert_no_completion()

    def assert_no_completion(self):
        self.assertFalse(self.parsed.exists())
        self.assertFalse(self.indexed.exists())
        self.assertFalse(self.receipt.exists())

    def test_only_pending_job_selected_and_ambiguous_selection_stops(self):
        other = self.job.with_name(f"scholar-{uuid4()}")
        shutil.copytree(self.job, other)
        with self.assertRaises(SystemExit):
            self.run_import("--allow-provider")
        self.parser.assert_not_called()
        self.request.assert_not_called()
        (other / "indexed.json").write_text("{}")
        self.assertEqual(zotero.pending_job(), self.job)
        self.receipt.write_text("{}")
        with self.assertRaisesRegex(ValueError, "0 pending"):
            zotero.pending_job()

    def test_parse_alone_emits_no_tag_notice(self):
        self.parser.return_value = article.validate_bundle(EXAMPLE, source=PDF)
        with redirect_stdout(io.StringIO()):
            semantic.main(
                ["parse", str(self.job / "input.pdf"), str(self.bundle), "--allow-provider"]
            )
        self.parser.assert_called_once()
        self.request.assert_not_called()
        self.assert_no_completion()

    def test_failed_parse_or_invalid_retry_never_announces_or_uploads(self):
        self.parser.side_effect = ValueError("failed extraction")
        with self.assertRaises(SystemExit):
            self.run_import("--allow-provider")
        self.parser.assert_called_once()
        self.assert_no_completion()
        self.bundle.mkdir()
        (self.bundle / "receipt.json").write_text("{}")
        with self.assertRaises(SystemExit):
            self.run_import(str(self.job))
        self.parser.assert_called_once()
        self.request.assert_not_called()
        self.assert_no_completion()

    def test_changed_source_never_announces_or_uploads(self):
        def change_source(pdf, bundle, **kwargs):
            (self.job / "source.json").write_text(json.dumps(dict(self.source, key="OTHER123")))
            return article.validate_bundle(EXAMPLE, source=pdf, destination=bundle)

        self.parser.side_effect = change_source
        with self.assertRaises(SystemExit):
            self.run_import("--allow-provider")
        self.assert_no_completion()
        self.request.assert_not_called()

    def test_timeout_then_retry_reuses_bundle_and_notifies_only_after_indexing(self):
        parse_id = str(uuid4())
        digest = hashlib.sha256(PDF.read_bytes()).hexdigest()
        notice = {"source": self.source, "source_sha256": digest}
        ready = False

        def parse(pdf, bundle, *, allow_provider, expected_sha256=None):
            self.assertTrue(allow_provider)
            self.assertIsNone(expected_sha256)
            self.assert_no_completion()
            return article.validate_bundle(EXAMPLE, source=pdf, destination=bundle)

        def request(method, endpoint, data=None):
            self.assert_no_completion()
            if method == "POST":
                self.assertEqual(endpoint, "content/uploads")
                self.assertEqual(data["source"], SOURCE)
                return {"ready": True, "id": parse_id}
            self.assertEqual((method, endpoint), ("GET", f"content/articles/{parse_id}/status"))
            return {
                **{k: SOURCE[k] for k in ("manager", "library", "key", "attachment_key")},
                "parse_id": parse_id,
                "source_sha256": digest,
                "manifest_sha256": data_hash,
                "embedding_ready": ready,
            }

        data_hash = json.loads((EXAMPLE / "receipt.json").read_bytes())["manifest_sha256"]
        self.parser.side_effect = parse
        self.request.side_effect = request
        result = self.run_import("--allow-provider")
        self.assertFalse(result["local_parse_removed"])
        self.assertEqual((self.job / "input.pdf").read_bytes(), PDF.read_bytes())
        self.assertTrue((self.bundle / "out/document.json").is_file())
        self.assert_no_completion()

        ready = True
        result = self.run_import()
        self.parser.assert_called_once()
        self.assertTrue(result["local_parse_removed"])
        self.assertFalse(self.bundle.exists())
        self.assertFalse(self.parsed.exists())
        self.assertEqual(json.loads(self.indexed.read_bytes()), notice)
        self.assertEqual(
            json.loads(self.receipt.read_bytes()), {"parse_id": parse_id, "source_sha256": digest}
        )
        self.assertFalse((self.job / "input.pdf").exists())
        self.assertEqual(json.loads((self.job / "source.json").read_bytes()), self.source)
