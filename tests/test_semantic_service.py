"""Live HTTP + PostgreSQL tests. Set SCHOLAR_TEST_PGVECTOR=1 for vector cases.

The service fixture creates disposable databases from template0. The default
test cases never install pgvector, so they also cover metadata-only hosts.
"""

import base64
import hashlib
import io
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

from fridica_scholar import Library, semantic, zotero
from fridica_scholar.article import validate_bundle
from fridica_scholar.embedding import load_encoder
from fridica_scholar.semantic import SemanticLibrary

if __package__:
    from .test_embedding import uncertain_attributes
    from .test_service import ROOT, ServiceFixture
else:
    from test_embedding import uncertain_attributes
    from test_service import ROOT, ServiceFixture

EXAMPLE = ROOT / "docs/p4/example"
ITEM = {"manager": "zotero", "library": "groups/42", "key": "ABC12345", "version": 1}
SOURCE = {**ITEM, "attachment_key": "ATTACH01", "version": 2}
MANIFEST = (EXAMPLE / "out/document.json").read_bytes()
PNG = (EXAMPLE / "out/pages/0001.png").read_bytes()
PGVECTOR = unittest.skipUnless(os.environ.get("SCHOLAR_TEST_PGVECTOR") == "1", "requires pgvector")


class SemanticServiceTests(ServiceFixture):
    def setUp(self):
        super().setUp()
        self.grants = [
            {"manager": "zotero", "library": library, "role": role, "token": secrets.token_hex(24)}
            for library, role in (
                ("groups/42", "curator"),
                ("groups/42", "reader"),
                ("groups/42", "worker"),
                ("groups/43", "curator"),
                ("groups/42", "worker"),
            )
        ]

    def clients(self, url):
        self.metadata = Library(url, self.curator)
        self.writer, self.reader, self.worker, self.other, self.peer = (
            SemanticLibrary(url, grant["token"]) for grant in self.grants
        )

    def seed(self):
        return self.metadata.import_paper(
            {
                "title": "Illustrative study",
                "doi": "10.1000/Study",
                "year": 2025,
                "external": {**ITEM, "collections": ["C1"], "tags": ["review"]},
            }
        )["id"]

    def sql(self, statement):
        # Use libpq's test environment. Keep passwords out of process arguments.
        name = self.database.rsplit("/", 1)[1]
        subprocess.run(
            ["psql", "-Xwq", "-v", "ON_ERROR_STOP=1", "-d", name, "-c", statement], check=True
        )

    def write_manifest(self, bundle, doc):
        raw = json.dumps(doc).encode()
        (bundle / "out/document.json").write_bytes(raw)
        receipt = json.loads((bundle / "receipt.json").read_bytes())
        receipt["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
        (bundle / "receipt.json").write_text(json.dumps(receipt))

    def replace(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle = shutil.copytree(EXAMPLE, Path(temp) / "revised")
            pdf = bundle / "input.pdf"
            pdf.write_bytes(pdf.read_bytes() + b"\n")
            doc = json.loads(MANIFEST)
            doc["source_sha256"] = hashlib.sha256(pdf.read_bytes()).hexdigest()
            self.write_manifest(bundle, doc)
            return self.writer.upload(bundle, {**SOURCE, "version": 3}, pdf=pdf)["id"]

    def test_lexical_questions_match_local_evidence_and_respect_scope(self):
        with self.server(self.grants) as url:
            self.clients(url)
            self.seed()
            self.writer.upload(EXAMPLE, SOURCE)
            question = "How do clouds vary with latitude in summer?"
            response = self.reader.search(question)
            (hit,) = response["results"]
            self.assertEqual(hit["match_type"], "lexical")
            self.assertEqual(hit["doi"], "10.1000/study")
            self.assertEqual(hit["evidence"][0]["unit_id"], "p1b2")
            self.assertFalse(self.other.search(question)["results"])
            self.assertFalse(self.reader.search(question, filters={"tag": "other"})["results"])
            for query in ("cloud missing", "How do clouds affect precipitation on mars?"):
                self.assertFalse(self.reader.search(query)["results"])

    def test_lexical_search_across_columns_preserves_separate_citations(self):
        with self.server(self.grants) as url, tempfile.TemporaryDirectory() as temp:
            self.clients(url)
            self.seed()
            bundle = shutil.copytree(EXAMPLE, Path(temp) / "columns")
            doc = json.loads(MANIFEST)
            page = doc["pages"][0]
            left, figure, right = (page["blocks"][i] for i in (2, 4, 6))
            page["blocks"] = [left, figure, right]
            left.update(id="p1b1", bbox_pt=[36, 458, 230, 485])
            figure.update(id="p1b2", bbox_pt=[260, 52, 468, 205])
            right.update(id="p1b3", bbox_pt=[260, 215, 468, 245])
            left["content"]["text"] = "Internal waves"
            right["content"]["text"] = "depend on buoyancy."
            self.write_manifest(bundle, doc)
            self.writer.upload(bundle, SOURCE)

            (hit,) = self.reader.search("waves buoyancy")["results"]
            regions = {r["unit_id"]: r for r in hit["evidence"]}
            self.assertEqual(set(regions), {"p1b1", "p1b3"})
            for block, side, neighbor in [(left, "after", right), (right, "before", left)]:
                region = regions[block["id"]]
                self.assertEqual(region["excerpt"], block["content"]["text"])
                self.assertEqual(region["bbox_pt"], block["bbox_pt"])
                self.assertEqual(
                    region["context"][side],
                    {
                        "unit_id": neighbor["id"],
                        "page": 1,
                        "bbox_pt": neighbor["bbox_pt"],
                        "excerpt": neighbor["content"]["text"],
                        "inferred": True,
                    },
                )
            # The figure caption is searchable separately, never as part of the sentence.
            self.assertEqual(self.reader.search("waves cloud")["results"], [])

    def test_lexical_search_returns_full_evidence_without_indexing_hypotheses(self):
        with self.server(self.grants) as url, tempfile.TemporaryDirectory() as temp:
            self.clients(url)
            self.seed()
            bundle = shutil.copytree(EXAMPLE, Path(temp) / "uncertain")
            doc = json.loads(MANIFEST)
            equation, figure = doc["pages"][0]["blocks"][3:5]
            equation["content"].update(text=None, latex=None, label="EquationLabel")
            figure["content"].update(labels=[], description=None)
            equation["attributes"], figure["attributes"] = uncertain_attributes()
            self.write_manifest(bundle, doc)
            self.writer.upload(bundle, SOURCE)
            for query, block, excerpt in [
                ("Cloudiness", figure, figure["content"]["caption"]),
                ("EquationLabel", equation, "EquationLabel"),
            ]:
                (hit,) = self.reader.search(query)["results"]
                (region,) = hit["evidence"]
                self.assertEqual(region["unit_id"], block["id"])
                self.assertEqual(region["excerpt"], excerpt)
                self.assertEqual(region["attributes"], block["attributes"])
            for hidden in ("rho", "Hypothesis", "Trend", "Paragraphs"):
                self.assertEqual(self.reader.search(hidden)["results"], [])

    def test_scope_filters_lexical_and_restart_without_pgvector(self):
        with self.server(self.grants) as url:
            self.clients(url)
            paper = self.seed()
            for ordinary in (self.curator, self.agent):
                with self.rejected(401):
                    SemanticLibrary(url, ordinary).search("Ntotal")
            with self.rejected(401):
                self.reader.health()
            with self.rejected(403):
                self.reader.upload(EXAMPLE, SOURCE)
            with self.rejected(403):
                self.other.upload(EXAMPLE, SOURCE)
            with self.rejected(403):
                self.worker.search("Ntotal")
            with self.rejected(403):
                self.reader.work_once(load_encoder("baseline"))
            with self.rejected(404):
                self.writer.upload(EXAMPLE, {**SOURCE, "key": "MISSING"})
            with self.rejected(409):
                self.writer.upload(EXAMPLE, {**SOURCE, "paper_id": str(uuid.uuid4())})
            with self.rejected(409):
                self.writer.upload(EXAMPLE, {**SOURCE, "paper_id": paper, "doi": "10.1000/other"})

            uploaded = self.writer.upload(
                EXAMPLE,
                {**SOURCE, "paper_id": paper, "doi": "10.1000/study"},
                pdf=EXAMPLE / "input.pdf",
            )
            self.assertTrue(uploaded["ready"])
            self.assertEqual(uploaded["paper_id"], paper)
            self.assertEqual(self.writer.upload(EXAMPLE, SOURCE)["id"], uploaded["id"])
            self.assertNotIn("Ntotal", json.dumps(self.metadata.paper(paper)))
            self.assertNotIn("Ntotal", json.dumps(self.metadata.events(paper)))
            with self.rejected(409):
                self.worker.work_once(load_encoder("baseline"))

        with self.server(self.grants) as url:
            self.clients(url)
            prefix = "content/articles/" + uploaded["id"]
            self.assertEqual(self.reader._artifact(prefix, 1), PNG)
            for unauthorized in (self.other, self.worker):
                with self.rejected(404 if unauthorized is self.other else 403):
                    unauthorized._artifact(prefix, 1)
            with self.rejected(403):
                self.reader.delete(uploaded["id"])
            self.assertEqual(self.other.search("Ntotal")["results"], [])
            with self.rejected(403):
                self.other.search("Ntotal", filters={"library": "groups/42"})

            author = self.metadata.create_author("Test Reader")["id"]
            self.metadata.set_authorship(paper, author, "confirmed", expected_revision=0)
            filters = {
                "author_ids": [author],
                "year_from": 2025,
                "collection": "C1",
                "tag": "review",
            }
            response = self.reader.search("Ntotal", encoder="baseline", filters=filters)
            self.assertEqual(response["fallback"], "pgvector_unavailable")
            (hit,) = response["results"]
            self.assertEqual(hit["paper_id"], paper)
            (region,) = hit["evidence"]
            self.assertEqual(
                (region["parse_id"], region["unit_id"], region["kind"]),
                (uploaded["id"], "p1b4", "equation"),
            )
            self.assertIn("Ntotal", region["excerpt"])
            for override in ({"tag": "wrong"}, {"year_to": 2024}, {"collection": "C2"}):
                self.assertEqual(self.reader.search("Ntotal", filters=override)["results"], [])
            (exact,) = self.reader.search("https://doi.org/10.1000/STUDY", reranker="baseline")[
                "results"
            ]
            self.assertTrue(exact["pinned"])
            self.assertNotIn("rerank_score", exact)
            self.assertEqual(self.reader.search("Helvetica")["results"], [])
            (style,) = self.reader.search("Helvetica", style=True)["results"]
            self.assertEqual(style["evidence"][0]["kind"], "style")
            self.writer.delete(uploaded["id"])
            self.assertEqual(self.reader.search("Ntotal")["results"], [])
            with self.rejected(404):
                self.reader._artifact(prefix, 1)
            self.assertEqual(self.metadata.paper(paper)["id"], paper)

    def test_deleted_attachment_cannot_be_republished_by_earlier_draft(self):
        with self.server(self.grants) as url:
            self.clients(url)
            self.seed()
            draft = self.writer._request(
                "POST",
                "content/uploads",
                {
                    "source": {**SOURCE, "version": 1},
                    "source_sha256": json.loads(MANIFEST)["source_sha256"],
                    "receipt": json.loads((EXAMPLE / "receipt.json").read_bytes()),
                },
            )
            prefix = "content/uploads/" + draft["id"]
            for i, data in enumerate((MANIFEST, PNG)):
                self.writer._request(
                    "PUT", f"{prefix}/{i}/0", {"data": base64.b64encode(data).decode()}
                )
            published = self.writer.upload(EXAMPLE, SOURCE)
            self.writer.delete(published["id"])
            with self.rejected(409):
                self.writer._request("POST", prefix + "/finish", {})
            self.assertEqual(self.reader.search("Ntotal")["results"], [])

    def test_pending_revision_cannot_replace_same_version_with_different_bytes(self):
        with self.server(self.grants) as url:
            self.clients(url)
            self.seed()
            existing = self.writer.upload(EXAMPLE, SOURCE)
            newer = {**SOURCE, "version": 3}
            doc = json.loads(MANIFEST)
            doc["source_sha256"] = "a" * 64
            raw = json.dumps(doc).encode()
            receipt = {
                **json.loads((EXAMPLE / "receipt.json").read_bytes()),
                "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            }
            draft = self.writer._request(
                "POST",
                "content/uploads",
                {
                    "source": newer,
                    "source_sha256": doc["source_sha256"],
                    "receipt": receipt,
                },
            )
            prefix = "content/uploads/" + draft["id"]
            for i, data in enumerate((raw, PNG)):
                self.writer._request(
                    "PUT", f"{prefix}/{i}/0", {"data": base64.b64encode(data).decode()}
                )
            self.assertEqual(self.writer.upload(EXAMPLE, newer)["id"], existing["id"])
            with self.rejected(409):
                self.writer._request("POST", prefix + "/finish", {})

    def test_staging_unsearchable_content_and_conflicting_parts(self):
        with self.server(self.grants) as url:
            self.clients(url)
            self.seed()
            request = {
                "source": SOURCE,
                "source_sha256": json.loads(MANIFEST)["source_sha256"],
                "receipt": json.loads((EXAMPLE / "receipt.json").read_bytes()),
            }
            draft = self.writer._request("POST", "content/uploads", request)
            self.assertFalse(draft["ready"])
            with self.rejected(404):
                self.reader._request("GET", f"content/articles/{draft['id']}/status")
            prefix = "content/uploads/" + draft["id"]
            first = {"data": base64.b64encode(MANIFEST).decode()}
            for _ in range(2):
                self.writer._request("PUT", prefix + "/0/0", first)
            with self.rejected(409):
                self.writer._request("PUT", prefix + "/0/0", {"data": "YQ=="})
            self.writer._request("PUT", prefix + "/1/0", {"data": "YQ=="})
            with self.rejected(400):
                self.writer._request("POST", prefix + "/finish", {})
            self.assertEqual(self.reader.search("Ntotal")["results"], [])
            with self.rejected(404):
                self.reader._artifact("content/articles/" + draft["id"], 1)
            self.writer.delete(draft["id"])

            # Exercise the real 512 KiB split and round-trip exact JSON bytes,
            # including formatting that a JSONB reserialization would discard.
            with tempfile.TemporaryDirectory() as temp:
                bundle = shutil.copytree(EXAMPLE, Path(temp) / "chunked")
                padded = MANIFEST + b" " * (512 * 1024)
                (bundle / "out/document.json").write_bytes(padded)
                receipt = {
                    **request["receipt"],
                    "manifest_sha256": hashlib.sha256(padded).hexdigest(),
                }
                (bundle / "receipt.json").write_text(json.dumps(receipt))
                upload = self.writer.upload(bundle, SOURCE)
                self.assertEqual(
                    self.reader._artifact("content/articles/" + upload["id"], 0), padded
                )

    @PGVECTOR
    def test_restricted_runtime_and_row_policies(self):
        # The dedicated pgvector test container has CREATEROLE. Only the
        # temporary role and the freshly migrated test database are used here.
        with self.server(self.grants) as url:
            self.clients(url)
            self.seed()
        name = self.database.rsplit("/", 1)[1]
        role = "api_" + secrets.token_hex(10)
        password = secrets.token_hex(24)
        psql = ["psql", "-XwqAt", "-v", "ON_ERROR_STOP=1", "-d", name]
        subprocess.run(
            psql, check=True, input=f"CREATE ROLE {role} LOGIN PASSWORD '{password}'", text=True
        )
        self.addCleanup(self.sql, f"DROP OWNED BY {role}; DROP ROLE {role}")
        self.sql(f"""
            GRANT USAGE ON SCHEMA public TO {role};
            GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role};
            REVOKE INSERT, UPDATE, DELETE ON _sqlx_migrations FROM {role};
            GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role};
        """)
        runtime = f"postgresql://{role}:{password}@" + self.database.split("@", 1)[1]
        with self.server(self.grants, runtime_url=runtime) as url:
            self.clients(url)
            upload = self.writer.upload(EXAMPLE, SOURCE)
            self.assertEqual(len(self.reader.search("Ntotal")["results"]), 1)
            self.assertEqual(self.other.search("Ntotal")["results"], [])
            rows = subprocess.check_output(
                [*psql, "-c", f"SET ROLE {role}; SELECT count(*) FROM scholar_parts"]
            )
            self.assertEqual(rows.strip(), b"0")
            self.writer.delete(upload["id"])

    @PGVECTOR
    def test_zotero_import_keeps_pdf_and_bundle_until_worker_commits(self):
        self.sql("CREATE EXTENSION vector")
        with self.server(self.grants) as url, tempfile.TemporaryDirectory() as temp:
            self.clients(url)
            self.seed()
            job = Path(temp) / "fridica-scholar-jobs" / f"scholar-{uuid.uuid4()}"
            job.mkdir(parents=True)
            pdf = job / "input.pdf"
            shutil.copyfile(EXAMPLE / "input.pdf", pdf)
            (job / "source.json").write_text(json.dumps(SOURCE))
            bundle = job / "bundle"
            # Reusing a bundle skips Codex but still checks the group in Zotero.
            doc = validate_bundle(EXAMPLE, source=pdf, destination=bundle)
            notice = {"source": SOURCE, "source_sha256": doc["source_sha256"]}
            parsed = job.with_suffix(".parsed.json")
            indexed = job.with_suffix(".indexed.json")
            receipt = job / "indexed.json"
            records = {
                SOURCE["key"]: {"itemType": "journalArticle", "DOI": "10.1000/Study"},
                SOURCE["attachment_key"]: {
                    "itemType": "attachment",
                    "parentItem": SOURCE["key"],
                    "linkMode": "imported_file",
                    "contentType": "application/pdf",
                    "md5": hashlib.md5(pdf.read_bytes(), usedforsecurity=False).hexdigest(),
                },
            }

            def desktop_item(library, key):
                self.assertEqual(library, SOURCE["library"])
                return {
                    "library": {"type": "group", "id": 42},
                    "key": key,
                    "version": 99,
                    "data": {"key": key, "version": 99, **records[key]},
                }

            def run_import():
                with (
                    patch.dict(
                        os.environ, SCHOLAR_URL=url, SCHOLAR_CONTENT_TOKEN=self.grants[0]["token"]
                    ),
                    patch.object(zotero, "_item", side_effect=desktop_item) as desktop,
                    redirect_stdout(io.StringIO()) as output,
                ):
                    self.assertEqual(semantic.main(["import", str(job), "--wait", "0"]), 0)
                self.assertEqual(
                    desktop.call_args_list,
                    [call(SOURCE["library"], key) for key in records],
                )
                return json.loads(output.getvalue())

            pending = run_import()
            self.assertFalse(pending["local_parse_removed"])
            self.assertEqual(pdf.read_bytes(), (EXAMPLE / "input.pdf").read_bytes())
            self.assertEqual((bundle / "out/document.json").read_bytes(), MANIFEST)
            self.assertEqual((bundle / "out/pages/0001.png").read_bytes(), PNG)
            self.assertFalse(parsed.exists())
            self.assertFalse(indexed.exists())
            self.assertFalse(receipt.exists())

            finished = self.worker.work_once(load_encoder("baseline", dimensions=64))
            self.assertEqual(finished["parse_id"], pending["id"])
            done = run_import()
            self.assertEqual(done["id"], pending["id"])
            self.assertTrue(done["local_parse_removed"])
            self.assertFalse(bundle.exists())
            self.assertFalse(pdf.exists())
            self.assertFalse(parsed.exists())
            self.assertEqual(json.loads(indexed.read_bytes()), notice)
            self.assertEqual(json.loads(receipt.read_bytes())["parse_id"], pending["id"])
            self.assertEqual(json.loads((job / "source.json").read_bytes()), SOURCE)

    @PGVECTOR
    def test_existing_parse_becomes_eligible_when_publication_doi_is_added(self):
        self.sql("CREATE EXTENSION vector")
        encoder = load_encoder("baseline", dimensions=64)
        with self.server(self.grants) as url:
            self.clients(url)
            paper = {"title": "Preprint", "external": ITEM}
            paper_id = self.metadata.import_paper(paper)["id"]
            parse = self.writer.upload(EXAMPLE, SOURCE)["id"]
            path = f"content/articles/{parse}/status"
            status = self.reader._request("GET", path)
            self.assertFalse(status["embedding_eligible"])
            self.assertEqual((status["paper_id"], status["doi"]), (paper_id, None))
            self.assertIsNone(self.worker.work_once(encoder))
            (hit,) = self.reader.search("Ntotal")["results"]
            self.assertEqual((hit["paper_id"], hit["doi"]), (paper_id, None))

            paper.update(arxiv_id="2501.12345", external={**ITEM, "version": 2})
            self.metadata.import_paper(paper)
            self.assertFalse(self.reader._request("GET", path)["embedding_eligible"])
            self.assertIsNone(self.worker.work_once(encoder))

            paper.update(doi="10.48550/arXiv.2501.12345")
            self.assertEqual(self.metadata.import_paper(paper)["id"], paper_id)
            status = self.reader._request("GET", path)
            self.assertTrue(status["embedding_eligible"])
            job = self.worker.work_once(encoder)
            for result in (status, job):
                self.assertEqual(result["parse_id"], parse)
                self.assertEqual(result["paper_id"], paper_id)
                self.assertEqual(result["doi"], "10.48550/arxiv.2501.12345")
            self.assertEqual(self.metadata.paper(job["paper_id"])["doi"], job["doi"])
            paper.update(doi="https://doi.org/10.1000/Study", external={**ITEM, "version": 3})
            self.assertEqual(self.metadata.import_paper(paper)["id"], paper_id)
            status = self.reader._request("GET", path)
            self.assertEqual(status["doi"], "10.1000/study")
            self.assertTrue(status["embedding_ready"])
            self.assertIsNone(self.worker.work_once(encoder))

    @PGVECTOR
    def test_missing_doi_blocks_inflight_work_but_preserves_committed_vectors(self):
        self.sql("CREATE EXTENSION vector")
        encoder = load_encoder("baseline", dimensions=64)
        with self.server(self.grants) as url:
            self.clients(url)
            self.seed()
            parse = self.writer.upload(EXAMPLE, SOURCE)["id"]
            self.worker.work_once(encoder)
            second = load_encoder("baseline", dimensions=128)
            claim = self.worker._request("POST", "content/claim", {"profile": second.profile})
            prefix = "content/jobs/" + claim["lease"]
            self.sql("DELETE FROM scholar_paper_ids WHERE scheme='doi'")
            with self.rejected(409):
                self.worker._artifact(prefix, 0)
            with self.rejected(409):
                self.worker._request(
                    "PUT",
                    prefix + "/vectors",
                    {"vectors": [{"unit_id": "article", "vector": second.query("one")}]},
                )
            status = self.reader._request("GET", f"content/articles/{parse}/status")
            self.assertFalse(status["embedding_eligible"])
            self.assertTrue(status["embedding_ready"])
            self.assertIsNone(self.reader.search("Ntotal", encoder=encoder)["fallback"])

    @PGVECTOR
    def test_embedding_status_tracks_only_current_committed_generations(self):
        self.sql("CREATE EXTENSION vector")
        encoder = load_encoder("baseline", dimensions=64)
        with self.server(self.grants) as url:
            self.clients(url)
            self.seed()
            uploaded = self.writer.upload(EXAMPLE, SOURCE)
            self.assertTrue(uploaded["ready"])
            path = f"content/articles/{uploaded['id']}/status"
            expected = {
                "parse_id": uploaded["id"],
                "paper_id": uploaded["paper_id"],
                "doi": "10.1000/study",
                **{k: SOURCE[k] for k in ("manager", "library", "key", "attachment_key")},
                "source_sha256": json.loads(MANIFEST)["source_sha256"],
                "manifest_sha256": hashlib.sha256(MANIFEST).hexdigest(),
                "embedding_eligible": True,
                "embedding_ready": False,
            }
            self.assertEqual(self.writer._request("GET", path), expected)
            for client, code in ((self.other, 404), (self.worker, 403), (self.metadata, 401)):
                with self.rejected(code):
                    client._request("GET", path)
            self.assertEqual(self.worker.work_once(encoder)["parse_id"], uploaded["id"])
            self.assertEqual(
                self.reader._request("GET", path), {**expected, "embedding_ready": True}
            )
            new = self.replace()
            with self.rejected(404):
                self.reader._request("GET", path)
            path = f"content/articles/{new}/status"
            self.assertFalse(self.reader._request("GET", path)["embedding_ready"])
            self.writer.delete(new)
            with self.rejected(404):
                self.reader._request("GET", path)

    @PGVECTOR
    def test_pgvector_activation_and_replacement(self):
        self.sql("CREATE EXTENSION vector")
        encoder = load_encoder("baseline", dimensions=128)
        with self.server(self.grants) as url:
            self.clients(url)
            paper = self.seed()
            old = self.writer.upload(EXAMPLE, SOURCE)["id"]
            job = self.worker.work_once(encoder)
            self.assertEqual((job["parse_id"], job["units"]), (old, 11))
            self.assertIsNone(self.worker.work_once(encoder))
        with self.server(self.grants) as url:
            self.clients(url)
            result = self.reader.search("Equator", encoder=encoder, reranker="baseline")
            self.assertEqual(result["profile_id"], job["profile_id"])
            self.assertIsNone(result["fallback"])
            self.assertTrue(result["reranked"])
            (hit,) = result["results"]
            self.assertEqual((hit["paper_id"], hit["doi"]), (paper, "10.1000/study"))
            self.assertEqual(hit["match_type"], "hybrid")
            self.assertIn("rerank_score", hit)
            self.assertTrue(all(e["parse_id"] == old for e in hit["evidence"]))
            self.assertEqual(self.other.search("Equator", encoder=encoder)["results"], [])
            self.assertEqual(
                self.reader.search("Equator", encoder=encoder, filters={"tag": "wrong"})["results"],
                [],
            )
            new_model = load_encoder("baseline", dimensions=64)
            self.assertEqual(
                self.reader.search("Equator", encoder=new_model)["fallback"], "index_unavailable"
            )
            claim = self.worker._request("POST", "content/claim", {"profile": new_model.profile})
            new = self.replace()
            self.assertNotEqual(new, old)
            with self.rejected(409):
                self.writer.upload(EXAMPLE, SOURCE)
            with self.rejected(404):
                self.reader._artifact("content/articles/" + old, 1)
            with self.rejected(409):
                self.worker._artifact("content/jobs/" + claim["lease"], 0)
            self.assertEqual(
                self.reader.search("Ntotal", encoder=encoder)["fallback"], "index_unavailable"
            )
            self.assertEqual(self.worker.work_once(encoder)["parse_id"], new)
            self.writer.delete(new)
            self.assertEqual(self.reader.search("Ntotal", encoder=encoder)["results"], [])

    @PGVECTOR
    def test_worker_lease_coverage_retries_and_expiry(self):
        self.sql("CREATE EXTENSION vector")
        encoder = load_encoder("baseline", dimensions=64)
        with self.server(self.grants) as url:
            self.clients(url)
            self.seed()
            self.writer.upload(EXAMPLE, SOURCE)
            claim = self.worker._request("POST", "content/claim", {"profile": encoder.profile})
            prefix = "content/jobs/" + claim["lease"]
            self.assertEqual(self.worker._artifact(prefix, 0), MANIFEST)
            self.assertIsNone(self.peer.work_once(encoder))
            with self.rejected(409):
                self.peer._artifact(prefix, 1)

            def submit(unit, vector):
                self.worker._request(
                    "PUT", prefix + "/vectors", {"vectors": [{"unit_id": unit, "vector": vector}]}
                )

            valid = encoder.query("one")
            submit("article", valid)
            submit("article", valid)
            for unit, vector in (
                ("extra", valid),
                ("article", [-v for v in valid]),
                ("page:1", [1.0]),
                ("page:1", [0.0] * 64),
            ):
                with self.rejected(400):
                    submit(unit, vector)
            with self.rejected(409):
                self.worker._request("POST", prefix + "/finish", {})
            status = f"content/articles/{claim['parse_id']}/status"
            self.assertFalse(self.reader._request("GET", status)["embedding_ready"])
            self.assertEqual(
                self.reader.search("Ntotal", encoder=encoder)["fallback"], "index_unavailable"
            )
            self.sql("UPDATE scholar_generations SET expires_at=now() - interval '1 minute'")
            self.assertFalse(self.reader._request("GET", status)["embedding_ready"])
            self.assertEqual(self.peer.work_once(encoder)["units"], 11)
            self.assertTrue(self.reader._request("GET", status)["embedding_ready"])
            with self.rejected(409):
                submit("article", valid)
