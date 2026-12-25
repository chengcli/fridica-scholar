"""Check desktop and synced Zotero counters with a synthetic PDF and no live services."""

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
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

    def test_ready_removes_only_the_verified_bundle(self):
        result = self.client.cleanup(self.job, self.parse_id)
        self.assertTrue(result["local_parse_removed"])
        self.assertFalse(self.bundle.exists())
        for path in (self.pdf, self.job / "source.json"):
            self.assertEqual(path.read_bytes(), self.original[path])

    def test_failed_indexed_receipt_preserves_parse_for_retry(self):
        with patch.object(zotero, "_write_json", side_effect=[None, OSError("disk full")]):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.client.cleanup(self.job, self.parse_id)
        self.assert_retained()
        self.assertFalse((self.job / "indexed.json").exists())
        result = self.client.cleanup(self.job, self.parse_id)
        self.assertTrue(result["local_parse_removed"])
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
        stack.enter_context(patch.object(zotero, "check_source"))
        self.parser = stack.enter_context(patch.object(semantic, "parse_pdf"))
        self.request = stack.enter_context(patch.object(semantic.SemanticLibrary, "_request"))

    def run_import(self, *args):
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()) as output:
            semantic.main(["import", "--wait", "0", *args])
        return json.loads(output.getvalue())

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

        def parse(pdf, bundle, *, allow_provider):
            self.assertTrue(allow_provider)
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
        self.assertEqual((self.job / "input.pdf").read_bytes(), PDF.read_bytes())
        self.assertEqual(json.loads((self.job / "source.json").read_bytes()), self.source)
