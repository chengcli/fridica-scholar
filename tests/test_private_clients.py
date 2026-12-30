"""Private library and shared-index companion behavior without live credentials."""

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
from threading import Event
from unittest.mock import Mock, call, patch
from uuid import uuid4

from fridica_scholar import Library, LibraryError, agent, article, semantic, zotero

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/p4/example"
PDF = EXAMPLE / "input.pdf"
DIGEST = hashlib.sha256(PDF.read_bytes()).hexdigest()
PROFILE = "1" * 64


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.db = Library(token="private")
        self.request = self.db._request = Mock(return_value={"id": str(uuid4())})

    @patch.dict(
        os.environ,
        {
            "SCHOLAR_LIBRARY_TOKEN": "alice",
            "SCHOLAR_TOKEN": "curator",
            "SCHOLAR_CONTENT_TOKEN": "other",
            "SCHOLAR_WORKER_TOKEN": "worker",
        },
        clear=True,
    )
    def test_account_selection(self):
        self.assertEqual(Library()._token, "alice")
        self.assertEqual(Library(token="delegate")._token, "delegate")
        self.assertEqual(semantic.SemanticLibrary()._token, "alice")
        self.assertEqual(semantic.SemanticLibrary(worker=True)._token, "worker")
        self.assertFalse(semantic.SemanticLibrary(token="dedicated").private)
        os.environ["SCHOLAR_LIBRARY_TOKEN"] = ""
        for client in (Library, semantic.SemanticLibrary):
            with self.assertRaises(ValueError):
                client()

    def test_private_actions_keep_notes_out_of_catalogue(self):
        entry, source = str(uuid4()), str(uuid4())
        self.db.me()
        self.db.update_paper(entry, expected_revision=2, notes="Draft", tags=[])
        paper = {"title": "Test", "doi": "10.1000/example"}
        self.db.import_paper(dict(paper, notes="Draft"), restore=True)
        self.db.detach_source(source)
        self.db.remove_paper(entry)
        self.db.catalogue_article(paper["doi"])
        self.db.curate_article(dict(paper, evidence="Verified"))
        self.assertEqual(
            self.request.call_args_list,
            [
                call("GET", "library/me"),
                call(
                    "PATCH",
                    f"papers/{entry}",
                    {"expected_revision": 2, "notes": "Draft", "tags": []},
                ),
                call("POST", "papers", {**paper, "restore": True}),
                call("DELETE", f"library/sources/{source}"),
                call("DELETE", f"papers/{entry}"),
                call("POST", "catalogue/lookup", {"doi": paper["doi"]}),
                call("POST", "catalogue/articles", dict(paper, evidence="Verified")),
            ],
        )

    def test_ris_doi_lookup_and_unavailable_provider(self):
        data = (
            "TY  - JOUR\nTI  - Convection over a frozen ocean\nAU  - Person, A\n"
            "PY  - 2002\nKW  - Private\nSN  - 1234-5679\nER  -\n"
        )
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "ocean.ris"
            file.write_text(data)
            for response in ({"doi": "10.1000/paper"}, LibraryError(502, "busy")):
                self.request.reset_mock()
                self.request.side_effect = [{}, response, {"id": str(uuid4())}]
                self.db.import_ris(file, stream="Earth")
                _, lookup, save = self.request.call_args_list
                self.assertEqual(lookup.args[:2], ("POST", "papers/resolve-doi"))
                self.assertNotIn("Private", json.dumps(lookup.args[2]))
                self.assertNotIn("issns", lookup.args[2])
                self.assertEqual(save.args[2]["external"]["tags"], ["Private"])
                self.assertEqual(
                    save.args[2].get("doi"),
                    None if isinstance(response, LibraryError) else response["doi"],
                )

    @patch.dict(
        os.environ,
        {
            "SCHOLAR_URL": "http://localhost:8710",
            "SCHOLAR_AGENT_TOKEN": "a" * 32,
            "SCHOLAR_CONTENT_TOKEN": "c" * 32,
        },
        clear=True,
    )
    def test_private_mcp_uses_only_the_verified_reader(self):
        with (
            patch.object(sys, "argv", ["fridica-scholar-mcp", "--private", "--semantic"]),
            patch.object(Library, "me", return_value={"write": True}) as me,
            patch.object(agent, "_serve") as serve,
            redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit):
                agent.main()
            serve.assert_not_called()
            me.return_value = {"write": False}
            agent.main()
            db, suggestions, reader, models = serve.call_args.args
            self.assertFalse(suggestions)
            self.assertTrue(serve.call_args.kwargs["private"])
            self.assertTrue(reader.private)
            self.assertEqual(reader._token, db._token)
            self.assertEqual(reader._token, os.environ["SCHOLAR_AGENT_TOKEN"])
            tools = agent._catalog(db, suggestions, reader, models, private=True)
            self.assertEqual(
                set(tools),
                {
                    "scholar_search",
                    "scholar_authors",
                    "scholar_paper",
                    "scholar_profile",
                    "scholar_history",
                    "scholar_semantic_search",
                },
            )

    def test_ris_replay_does_not_depend_on_file_path_or_row_order(self):
        data = (
            "TY  - JOUR\nID  - trial\nTI  - Multiple\n  lines\nAU  - Person, A\nAU  - Person, A\n"
            "SN  - 1234-5679\nJF  - Test\nPY  - 2002/02\nKW  - Sample\nDO  - https://doi.org/10.1000/Example\n"
            "L1  - file:///private/secret.pdf\nER  - \n"
        )
        no_doi = "TY  - JOUR\nTI  - Pending\nER  -\n"
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "export.ris"
            file.write_text(data + no_doi, encoding="utf-8-sig")
            self.db.import_ris(file, stream="EndNote")
            self.assertEqual(self.request.call_args_list[0], call("GET", "library/me"))
            first, pending = [c.args[2] for c in self.request.call_args_list[1:]]
            self.assertNotIn("doi", pending)
            self.assertNotIn("/private", json.dumps(first))
            self.assertEqual(first["title"], "Multiple lines")
            self.assertEqual(first["contributors"], [{"name": "Person, A"}] * 2)
            self.assertEqual(first["doi"], "10.1000/example")
            self.assertEqual(first["issns"], ["1234-5679"])
            self.assertEqual(first["year"], 2002)
            self.assertEqual(first["external"]["tags"], ["Sample"])
            self.assertEqual(first["external"]["library"], "EndNote")
            file = file.with_name("new.ris")
            file.write_text(no_doi + data.replace("Multiple", "Revised"))
            self.db.import_ris(file, stream="EndNote", version=2)
            updated = self.request.call_args.args[2]["external"]
            self.assertEqual(updated, dict(first["external"], version=2))
            self.assertEqual(
                self.request.call_args_list[-2].args[2]["external"]["key"],
                pending["external"]["key"],
            )
            self.request.reset_mock()
            for invalid in (data + "TY  - JOUR", data + data.replace("Multiple", "Different")):
                file.write_text(invalid)
                with self.assertRaises(ValueError):
                    self.db.import_ris(file, stream="EndNote")
                self.request.assert_not_called()


class ProcessingTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        parent = Path(stack.enter_context(tempfile.TemporaryDirectory())) / zotero.JOBS
        self.job = parent / f"scholar-{uuid4()}"
        self.job.mkdir(parents=True)
        self.source = {
            "manager": "zotero",
            "library": "users/42",
            "key": "PARENT42",
            "attachment_key": "ATTACH42",
            "version": 3,
            "client_version": 77,
            "doi": "10.1000/test",
            "paper_id": str(uuid4()),
        }
        shutil.copyfile(PDF, self.job / "input.pdf")
        (self.job / "source.json").write_text(json.dumps(self.source))
        self.batch = parent / f"batch-{uuid4()}.json"
        self.batch.write_text(
            json.dumps(
                {
                    "format": "scholar.zotero-batch/1",
                    "jobs": [{"job": self.job.name, "source": self.source, "sha256": DIGEST}],
                }
            )
        )
        self.lease = str(uuid4())
        self.identity = {k: self.source[k] for k in ("paper_id", "doi")}
        self.ready = dict(
            self.identity,
            status="ready",
            parse_id=str(uuid4()),
            profile_id=PROFILE,
        )
        stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "SCHOLAR_LIBRARY_TOKEN": "private",
                    "SCHOLAR_EMBEDDING_PROFILE_ID": PROFILE,
                },
                clear=True,
            )
        )
        stack.enter_context(patch.object(zotero, "check_source"))
        self.request = stack.enter_context(patch.object(semantic.SemanticLibrary, "_request"))
        self.provider = stack.enter_context(patch.object(article, "_run_provider"))
        self.parser = stack.enter_context(patch.object(semantic, "parse_pdf"))

    def run_import(self, *args, batch=False):
        arguments = ["--batch", str(self.batch)] if batch else [str(self.job)]
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(semantic.main(["import", "--wait", "0", *args, *arguments]), 0)
        return json.loads(out.getvalue())

    def test_ready_reuse_only_discards_integrity_checked_export(self):
        self.request.return_value = self.ready
        result = self.run_import()
        self.assertTrue(result["reused"])
        self.assertTrue((self.job / "indexed.json").is_file())
        self.assertFalse((self.job / "input.pdf").exists())
        self.request.assert_called_once_with(
            "POST",
            "library/content/plan",
            {
                "source": {k: v for k, v in self.source.items() if k != "client_version"},
                "profile_id": PROFILE,
            },
        )
        self.parser.assert_not_called()

    def test_batch_follows_existing_lease_and_rechecks_grant(self):
        self.request.side_effect = [dict(self.identity, status="wait"), self.ready]
        result = self.run_import("--allow-provider", batch=True)
        self.assertEqual(result["indexed"], 1)
        self.assertEqual(result["jobs"][0]["parse_id"], self.ready["parse_id"])
        self.assertEqual(self.request.call_args_list[0].args[2]["source_sha256"], DIGEST)
        self.assertNotIn("source_sha256", self.request.call_args_list[1].args[2])
        self.provider.assert_not_called()
        self.request.side_effect = [dict(self.identity, status="parse")]
        self.assertEqual(self.run_import(batch=True)["pending"], 1)

    def test_wait_keeps_unprocessed_copy_and_makes_no_provider_call(self):
        self.request.return_value = dict(self.identity, status="wait")
        self.assertEqual(self.run_import("--allow-provider")["status"], "pending")
        self.parser.assert_not_called()
        self.assertTrue((self.job / "input.pdf").exists())
        self.assertFalse((self.job / "indexed.json").exists())

    def test_two_sources_wait_for_one_parser_without_blocking_it(self):
        follower = self.job.parent / f"scholar-{uuid4()}"
        shutil.copytree(self.job, follower)
        source = dict(self.source, key="PARENT43", attachment_key="ATTACH43")
        (follower / "source.json").write_text(json.dumps(source))
        manifest = json.loads(self.batch.read_text())
        manifest["jobs"].append({"job": follower.name, "source": source, "sha256": DIGEST})
        self.batch.write_text(json.dumps(manifest))
        uploaded = Event()

        def request(method, path, body=None):
            if path.endswith("/plan"):
                if body["source"]["key"] == self.source["key"]:
                    return dict(self.identity, status="parse", lease=self.lease)
                if "source_sha256" in body:
                    return dict(self.identity, status="wait")
                self.assertTrue(uploaded.wait(5))
                return self.ready
            if path.endswith("/uploads"):
                return {"id": self.ready["parse_id"], "ready": False}
            if method == "PUT":
                return {}
            if path.endswith("/finish"):
                uploaded.set()
                return {"id": self.ready["parse_id"], "ready": True}
            return dict(
                self.source,
                parse_id=self.ready["parse_id"],
                embedding_ready=True,
                profile_id=PROFILE,
                source_sha256=DIGEST,
                manifest_sha256=json.loads((EXAMPLE / "receipt.json").read_bytes())[
                    "manifest_sha256"
                ],
            )

        def extract(staging, timeout, *, cancel):
            shutil.copytree(EXAMPLE / "out", staging / "out", dirs_exist_ok=True)
            shutil.copyfile(EXAMPLE / "receipt.json", staging / "receipt.json")

        self.request.side_effect = request
        self.provider.side_effect = extract
        result = self.run_import("--allow-provider", batch=True)
        self.assertEqual(result["indexed"], 2)
        self.provider.assert_called_once()
        self.assertTrue(result["jobs"][1]["reused"])

    def test_other_profile_or_source_cannot_acknowledge_receipt(self):
        for changes in ({"profile_id": "2" * 64}, {"paper_id": str(uuid4())}):
            self.request.return_value = dict(self.ready, **changes)
            with self.assertRaises(ValueError):
                semantic.SemanticLibrary().plan(self.source)
        self.assertTrue((self.job / "input.pdf").exists())
        self.assertFalse((self.job / "indexed.json").exists())

    def test_foreign_ready_parse_cannot_delete_private_bundle(self):
        bundle = self.job / "bundle"
        bundle.mkdir()
        (bundle / "evidence").write_text("preserve")
        self.request.side_effect = [self.ready, {"parse_id": self.ready["parse_id"]}]
        self.assertTrue(self.run_import()["reused"])
        self.assertEqual((bundle / "evidence").read_text(), "preserve")
        self.assertTrue((self.job / "input.pdf").exists())

    def test_lease_precedes_extraction_and_binds_upload_and_cleanup(self):
        lease = dict(self.identity, status="parse", lease=self.lease)
        parse_id = self.ready["parse_id"]
        status = dict(
            self.source,
            parse_id=parse_id,
            embedding_ready=True,
            profile_id=PROFILE,
            source_sha256=DIGEST,
            manifest_sha256=json.loads((EXAMPLE / "receipt.json").read_bytes())["manifest_sha256"],
        )
        self.request.side_effect = [
            lease,
            lease,
            {"id": parse_id, "ready": False},
            {},
            {},
            {"id": parse_id, "ready": True},
            status,
        ]

        def extract(staging, timeout, *, cancel):
            self.assertEqual(self.request.call_count, 1)
            shutil.copytree(EXAMPLE / "out", staging / "out", dirs_exist_ok=True)
            shutil.copyfile(EXAMPLE / "receipt.json", staging / "receipt.json")

        self.provider.side_effect = extract
        result = self.run_import("--allow-provider", batch=True)
        self.assertEqual(result["indexed"], 1)
        self.assertFalse((self.job / "input.pdf").exists())
        self.assertFalse((self.job / "bundle").exists())
        self.assertEqual(self.request.call_args_list[1].args[2]["lease"], self.lease)
        self.assertEqual(self.request.call_args_list[2].args[2]["lease"], self.lease)
        self.assertEqual(self.request.call_args_list[2].args[1], "library/content/uploads")
        self.assertEqual(
            self.request.call_args,
            call("GET", f"library/content/articles/{parse_id}/status?profile_id={PROFILE}"),
        )

    def test_private_search_route(self):
        self.request.return_value = {"results": []}
        semantic.SemanticLibrary().search("clouds")
        self.assertEqual(self.request.call_args.args[1], "library/content/search")

    def test_file_manager_previews_before_opening_a_pdf(self):
        source = dict(self.source, manager="ris", library="EndNote", key="key")
        source.pop("client_version")
        self.request.return_value = self.ready
        client = semantic.SemanticLibrary()
        plan = client.import_pdf(self.job / "missing.pdf", self.job / "bundle", source)
        self.assertEqual(plan["status"], "ready")
        self.parser.assert_not_called()
        self.request.return_value = dict(self.identity, status="parse")
        with self.assertRaisesRegex(ValueError, "allow-provider"):
            client.import_pdf(PDF, self.job / "bundle", source)
        self.assertNotIn("source_sha256", self.request.call_args.args[2])

    def test_stale_attempt_cannot_begin_upload(self):
        source = dict(self.source, manager="ris", library="Export")
        source.pop("client_version")
        client = semantic.SemanticLibrary()
        self.request.side_effect = [
            dict(self.identity, status="parse"),
            dict(self.identity, status="parse", lease=self.lease),
            LibraryError(409, "expired"),
        ]
        with self.assertRaises(LibraryError):
            client.import_pdf(PDF, EXAMPLE, source)
        self.assertEqual(self.request.call_args.args[2]["lease"], self.lease)
        self.assertEqual({c.args[1] for c in self.request.call_args_list}, {"library/content/plan"})
