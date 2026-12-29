"""End-to-end account isolation and reuse tests against disposable PostgreSQL."""

import json
import secrets
import subprocess
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fridica_scholar import Library, LibraryError
from fridica_scholar.embedding import load_encoder
from fridica_scholar.semantic import SemanticLibrary

if __package__:
    from .test_semantic_service import EXAMPLE, ITEM, PGVECTOR, SOURCE
    from .test_service import ServiceFixture
else:
    from test_semantic_service import EXAMPLE, ITEM, PGVECTOR, SOURCE
    from test_service import ServiceFixture

DOI = "10.1000/study"
DIGEST = json.loads((EXAMPLE / "out/document.json").read_bytes())["source_sha256"]


def account():
    return {
        "id": str(uuid.uuid4()),
        "token": secrets.token_hex(24),
        "agent_token": secrets.token_hex(24),
    }


def submission(label):
    return {
        "title": label,
        "doi": "https://doi.org/10.1000/STUDY",
        "contributors": [{"name": label}],
        "external": {**ITEM, "tags": [label], "collections": ["read"]},
    }


class PrivateLibraryTests(ServiceFixture):
    def setUp(self):
        super().setUp()
        self.accounts = [account(), account(), account()]

    def sql(self, statement):
        name = self.database.rsplit("/", 1)[1]
        return subprocess.check_output(
            ["psql", "-XwqAt", "-v", "ON_ERROR_STOP=1", "-d", name],
            text=True,
            input=statement,
        ).strip()

    def denied(self, code, operation, *args, **kwargs):
        with self.assertRaises(LibraryError) as caught:
            operation(*args, **kwargs)
        self.assertEqual(caught.exception.status, code)

    def test_isolation_and_edition_curation(self):
        with self.server(accounts=self.accounts) as url:
            alice, bob, other = [Library(url, a["token"]) for a in self.accounts]
            reader = Library(url, self.accounts[0]["agent_token"])
            curator = Library(url, self.curator)
            with ThreadPoolExecutor(2) as pool:
                a, b = list(
                    pool.map(
                        lambda x: x[0].import_paper(submission(x[1])),
                        [(alice, "SecretA"), (bob, "SecretB")],
                    )
                )
            self.assertNotEqual(a["id"], b["id"])
            self.assertEqual(a["article_id"], b["article_id"])
            self.assertEqual(a, alice.import_paper(submission("SecretA")))
            self.assertEqual(reader.paper(a["id"]), a)
            self.assertEqual(other.papers(), [])
            self.assertEqual(curator.papers(), [])
            self.assertEqual(alice.papers(tag="SecretB"), [])
            self.assertEqual(bob.papers(text="SecretA"), [])
            self.assertNotIn(
                "SecretB", json.dumps(alice.papers(library=ITEM["library"]))
            )
            self.assertNotEqual(
                alice.bylines(a["id"])[0]["id"], bob.bylines(b["id"])[0]["id"]
            )
            self.assertEqual(alice.inventory()["papers"], 1)
            self.assertEqual(other.inventory()["papers"], 0)
            self.denied(404, bob.paper, a["id"])
            self.denied(404, alice.events, b["id"])
            self.denied(404, alice.bylines, b["id"])
            self.denied(404, alice.remove_paper, b["id"])
            self.denied(403, reader.import_paper, submission("SecretA"))
            self.denied(404, other.catalogue_article, DOI)
            self.assertEqual(other.catalogue(), [])
            self.denied(403, alice.create_author, "Someone")
            self.assertEqual(curator.inventory()["papers"], 0)
            person = curator.create_author("A. Lee", orcid="0000-0002-1825-0097")
            decision = {
                "doi": DOI,
                "title": "Verified title",
                "year": 2025,
                "journal": {
                    "title": "Science",
                    "issn_l": "0036-8075",
                    "issns": ["1095-9203"],
                },
                "author_orcids": [person["orcid"]],
                "evidence": "Test record",
                "preprint_doi": "10.48550/arxiv.2501.12345",
            }
            curated = curator.curate_article(decision)
            self.assertEqual(curated["id"], a["article_id"])
            self.assertEqual(other.catalogue_article(DOI), curated)
            self.assertEqual(
                other.catalogue(
                    text="verified", issn="10959203", orcid=person["orcid"]
                ),
                [curated],
            )
            self.assertEqual(curator.catalogue(issn="0036-8075"), [curated])
            self.assertEqual(other.catalogue(text="SecretA"), [])
            self.assertEqual(other.papers(), [])
            self.assertNotIn("Secret", json.dumps(curated))
            self.assertEqual(bob.paper(b["id"])["journal_id"], curated["journal_id"])
            self.assertEqual(alice.authors()[0]["id"], person["id"])
            self.assertEqual(other.authors(), [])
            pre = alice.import_paper({"doi": "10.48550/arxiv.2501.12345v2"})
            self.assertNotEqual(pre["article_id"], a["article_id"])
            self.assertEqual(len(alice.papers(author_ids=[person["id"]])), 1)
            self.assertEqual(bob.paper(b["id"])["title"], "Verified title")
            identity = alice.me()
        self.accounts[0]["token"] = secrets.token_hex(24)
        with self.server(accounts=self.accounts) as url:
            self.assertEqual(Library(url, self.accounts[0]["token"]).me(), identity)

    def test_private_edits_multisource_and_tombstones(self):
        with (
            self.server(accounts=self.accounts) as url,
            tempfile.TemporaryDirectory() as tmp,
        ):
            alice = Library(url, self.accounts[0]["token"])
            bob = Library(url, self.accounts[1]["token"])
            first = alice.import_paper(submission("A"))
            record = Path(tmp) / "items.ris"
            record.write_text(
                "TY  - JOUR\nTI  - A\nDO  - 10.1000/study\nKW  - imported\nER  - \n"
            )
            (second,) = alice.import_ris(record, stream="EndNote")
            self.assertEqual(first["id"], second["id"])
            self.assertEqual(len(second["external_items"]), 2)
            self.assertEqual([second], alice.import_ris(record, stream="EndNote"))
            self.assertEqual(alice.papers(manager="zotero", tag="imported"), [])
            linked = alice.update_paper(
                first["id"],
                expected_revision=second["revision"],
                notes="my notes",
                tags=["starred"],
            )
            self.assertEqual(alice.papers(tag="starred"), [linked])
            self.denied(
                409,
                alice.update_paper,
                first["id"],
                expected_revision=second["revision"],
                notes="lost update",
            )
            source = first["external_items"][0]["source_id"]
            self.denied(404, bob.detach_source, source)
            alice.detach_source(source)
            self.assertEqual(len(alice.paper(first["id"])["external_items"]), 1)
            self.denied(409, alice.import_paper, submission("A"))
            alice.remove_paper(first["id"])
            self.assertEqual(alice.inventory()["papers"], 0)
            self.denied(409, alice.import_paper, submission("A"))
            restored = alice.import_paper(submission("A"), restore=True)
            self.assertEqual(restored["id"], first["id"])
            self.assertEqual(restored["notes"], "my notes")
            unknown = submission("pending")
            del unknown["doi"]
            unknown["external"]["key"] = "PENDING"
            pending = alice.import_paper(unknown)
            self.assertIsNone(pending["article_id"])
            after = alice.import_paper({**unknown, "doi": "10.1000/pending"})
            self.assertEqual(after["id"], pending["id"])
            self.assertIsNotNone(after["article_id"])

    @PGVECTOR
    def test_concurrent_shared_index_under_restricted_api_role(self):
        self.exercise_shared_index(explicit=True)

    @PGVECTOR
    def test_default_catalogue_reuse_under_restricted_api_role(self):
        self.exercise_shared_index(explicit=False)

    def exercise_shared_index(self, *, explicit):
        worker_token = secrets.token_hex(24)
        grants = [
            {
                "manager": "scholar",
                "library": "catalogue",
                "role": "worker",
                "token": worker_token,
            }
        ]
        self.sql("CREATE EXTENSION vector;")
        with self.server(accounts=self.accounts) as url:
            entries = [
                Library(url, a["token"]).import_paper(submission(name))
                for a, name in zip(self.accounts, ["Alice", "Bob", "Private"])
            ]
            aid = entries[0]["article_id"]
            libraries = [
                Library(url, a["token"]).me()["library_id"] for a in self.accounts
            ]
        if explicit:
            scope = uuid.uuid4()
            for library in libraries[:2]:
                self.sql(
                    f"INSERT INTO scholar_content_grants(library_id,article_id,reuse_scope) VALUES ('{library}','{aid}','{scope}');"
                )
        else:
            # Only the third library needs an override.
            self.sql(
                f"INSERT INTO scholar_content_grants(library_id,article_id,reuse_scope) VALUES ('{libraries[2]}','{aid}','{libraries[2]}');"
            )
        role = "private_" + secrets.token_hex(8)
        password = secrets.token_hex(24)
        self.sql(f"""CREATE ROLE {role} LOGIN PASSWORD '{password}';
           GRANT USAGE ON SCHEMA public TO {role};
           GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO {role};
           REVOKE INSERT,UPDATE,DELETE ON scholar_content_grants FROM {role};
           GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO {role};""")
        self.addCleanup(self.sql, f"DROP OWNED BY {role}; DROP ROLE {role};")
        runtime = f"postgresql://{role}:{password}@" + self.database.split("@", 1)[1]
        with self.server(grants, accounts=self.accounts, runtime_url=runtime) as url:
            clients = [
                SemanticLibrary(url, a["token"], private=True) for a in self.accounts
            ]
            worker = SemanticLibrary(url, worker_token, worker=True)
            self.assertEqual(
                self.sql(f"SET ROLE {role}; SELECT count(*) FROM scholar_sources;"), "0"
            )
            with ThreadPoolExecutor(2) as pool:
                results = list(
                    pool.map(
                        lambda c: c.plan(SOURCE, source_sha256=DIGEST), clients[:2]
                    )
                )
            self.assertCountEqual([r["status"] for r in results], ["parse", "wait"])
            w = next(i for i, r in enumerate(results) if r["status"] == "parse")
            alice, bob = clients[w], clients[1 - w]
            lease = results[w]["lease"]
            self.assertEqual(clients[2].plan(SOURCE)["status"], "parse")
            self.assertEqual(
                alice.plan(SOURCE, source_sha256=DIGEST, lease=lease)["lease"], lease
            )
            self.denied(409, bob.plan, SOURCE, source_sha256=DIGEST, lease=lease)
            uploaded = alice.upload(EXAMPLE, SOURCE, lease=lease)
            self.assertEqual(bob.plan(SOURCE)["status"], "embedding")
            encoder = load_encoder("baseline", dimensions=128)
            job = worker.work_once(encoder)
            self.assertEqual(job["parse_id"], uploaded["id"])
            self.assertIsNone(worker.work_once(encoder))
            self.assertEqual(bob.plan(SOURCE)["status"], "ready")
            self.assertTrue(bob.upload(EXAMPLE, SOURCE)["reused"])
            path = f"library/content/articles/{job['parse_id']}/status"
            self.assertNotIn("key", bob._request("GET", path))
            self.assertEqual(alice._request("GET", path)["key"], ITEM["key"])
            other_item = entries[1 - w]["id"]
            self.assertEqual(bob.current_parse(other_item), job["parse_id"])
            self.denied(404, bob.current_parse, entries[w]["id"])
            self.denied(404, clients[2].current_parse, entries[2]["id"])
            self.denied(404, clients[2].parsed_document, job["parse_id"])
            self.denied(404, clients[2].rendered_page, job["parse_id"], 1)
            self.assertEqual(
                bob.parsed_document(job["parse_id"]),
                json.loads((EXAMPLE / "out/document.json").read_bytes()),
            )
            self.assertEqual(
                bob.rendered_page(job["parse_id"], 1),
                (EXAMPLE / "out/pages/0001.png").read_bytes(),
            )
            with self.assertRaises(ValueError):
                bob.rendered_page(job["parse_id"], 0)
            result = bob.search("Equator", encoder=encoder, reranker="baseline")
            self.assertTrue(result["reranked"])
            self.assertIn("rerank_score", result["results"][0])
            if not explicit:
                self.denied(403, bob.plan, SOURCE, source_sha256=DIGEST, refresh=True)
                self.assertEqual(self.sql("SELECT count(*) FROM scholar_generations;"), "1")
                self.assertEqual(self.sql("SELECT count(*) FROM scholar_parse_receipts;"), "1")
            self.denied(404, clients[2]._request, "GET", path)
            self.assertEqual(
                clients[2].search("Ntotal", encoder=encoder)["results"], []
            )
            question = "How do clouds vary with latitude in summer?"
            self.assertEqual(bob.search(question)["results"][0]["doi"], DOI)
            self.assertEqual(clients[2].search(question)["results"], [])
            self.sql(
                f"UPDATE scholar_libraries SET default_profile_id=repeat('f',64) WHERE id='{libraries[1 - w]}';"
            )
            self.assertEqual(bob.plan(SOURCE)["status"], "embedding")
            self.assertFalse(bob._request("GET", path)["embedding_ready"])
            bob.profile_id = "f" * 64
            self.assertEqual(bob.plan(SOURCE)["status"], "embedding")
            bob.profile_id = job["profile_id"]
            (hit,) = bob.search("Equator", encoder=encoder)["results"]
            self.assertEqual(hit["paper_id"], entries[1 - w]["id"])
            self.assertTrue(hit["evidence"])
            self.assertNotIn(ITEM["key"], json.dumps(hit))
            alice.upload(EXAMPLE, {**SOURCE, "version": 3}, refresh=True)
            self.assertIsNone(bob.search("Equator", encoder=encoder)["fallback"])
            alice.remove_paper(entries[w]["id"])
            self.assertEqual(alice.search("Equator", encoder=encoder)["results"], [])
            self.assertEqual(len(bob.search("Equator", encoder=encoder)["results"]), 1)
            self.assertIsNotNone(worker.work_once(encoder))
            if explicit:
                self.sql(
                    f"UPDATE scholar_content_grants SET revoked_at=now() WHERE library_id='{libraries[1 - w]}';"
                )
            else:
                bob.remove_paper(entries[1 - w]["id"])
            self.assertEqual(bob.search("Ntotal", encoder=encoder)["results"], [])
            self.denied(404, bob._request, "GET", path)
            self.denied(404, bob.current_parse, other_item)
            self.denied(404, bob.parsed_document, job["parse_id"])
            self.denied(404, bob.rendered_page, job["parse_id"], 1)

    def test_resolving_pending_copy_attaches_to_existing_entry(self):
        with self.server(accounts=self.accounts) as url:
            user = Library(url, self.accounts[0]["token"])
            target = user.import_paper({"doi": DOI})
            unknown = submission("Citation")
            del unknown["doi"]
            waiting = user.import_paper(unknown)
            user.update_paper(
                waiting["id"],
                expected_revision=waiting["revision"],
                notes="Keep",
                tags=["imported"],
            )
            matched = user.import_paper(submission("Citation"))
            self.assertEqual(matched["id"], target["id"])
            self.assertEqual(matched["notes"], "Keep")
            self.assertEqual(user.papers(tag="imported"), [matched])
            self.assertEqual(user.papers(), [matched])
            self.assertEqual(user.import_paper(submission("Citation")), matched)
            self.assertEqual(len(user.bylines(matched["id"])), 1)

    def test_lease_expiry_and_source_revision(self):
        with self.server(accounts=self.accounts) as url:
            alice = SemanticLibrary(url, self.accounts[0]["token"], private=True)
            agent = SemanticLibrary(url, self.accounts[0]["agent_token"], private=True)
            alice.import_paper(submission("Alice"))
            self.denied(403, agent.plan, SOURCE, source_sha256=DIGEST)
            stale = alice.plan(SOURCE, source_sha256=DIGEST)["lease"]
            change = submission("changed")
            change["external"]["version"] = 2
            alice.import_paper(change)
            self.denied(409, alice.plan, SOURCE, source_sha256=DIGEST, lease=stale)
            self.sql(
                "UPDATE scholar_parse_slots SET expires_at=now()-interval '1 second';"
            )
            lease = alice.plan(SOURCE, source_sha256=DIGEST)["lease"]
            self.assertNotEqual(stale, lease)
            self.assertEqual(
                self.sql("SELECT count(*) FROM scholar_parse_receipts;"), "1"
            )
            self.denied(409, alice.upload, EXAMPLE, SOURCE, lease=stale)
            parsed = alice.upload(EXAMPLE, SOURCE, lease=lease)
            self.assertEqual(agent.plan(SOURCE)["parse_id"], parsed["id"])
            self.assertEqual(agent.search("Ntotal")["results"][0]["doi"], DOI)
            self.assertEqual(self.sql("SELECT count(*) FROM scholar_parses"), "1")
            helper = (EXAMPLE.parents[1] / "p5" / "purge_content.sql").read_text()
            query = f"SELECT pg_temp.scholar_purge_content('{parsed['article_id']}','{parsed['article_id']}');"
            # Catch only the operator guard. A successful purge or a different
            # error while still authorized must fail the test.
            self.sql(
                helper
                + "\nDO $$ BEGIN BEGIN PERFORM "
                + query[7:]
                + """
                RAISE EXCEPTION 'unexpected purge';
                EXCEPTION WHEN raise_exception THEN
                    IF SQLERRM <> 'Content is still authorized or leased' THEN RAISE; END IF;
                END; END $$;"""
            )
            alice.remove_paper(parsed["paper_id"])
            self.assertEqual(self.sql(helper + "\n" + query), "1")
            self.assertEqual(self.sql("SELECT count(*) FROM scholar_parts;"), "0")
            self.assertEqual(self.sql("SELECT count(*) FROM scholar_articles;"), "1")
