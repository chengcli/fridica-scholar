"""Library pages, curator decisions and status of the website, without a service."""

import json
import unittest
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from threading import Thread
from unittest.mock import Mock, create_autospec
from uuid import uuid4

from fridica_scholar import Library, LibraryError, website
from fridica_scholar.web_pages import _ACTS, _READS, Desk, Shelf, Status


def uid():
    return str(uuid4())


def paper(title, year, journal, *, author=None, doi=None, journal_id=None, tags=()):
    return {
        "id": uid(),
        "revision": 3,
        "title": title,
        "year": year,
        "journal": journal,
        "journal_id": journal_id,
        "doi": doi,
        "notes": "private note",
        "tags": list(tags),
        "collections": [],
        "contributors": [{"name": "A. Writer"}, {"name": "B. Writer"}],
        "authors": [author] if author else [],
        "external_items": [
            {
                "source_id": uid(),
                "manager": "zotero",
                "library": "users/1",
                "key": "K",
                "collections": ["Shelf"],
                "tags": [],
            }
        ],
    }


class PagesTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.person = {
            "id": uid(),
            "name": "A. Writer",
            "orcid": None,
            "status": "confirmed",
        }
        self.guess = {"id": uid(), "name": "B. Writer", "status": "suggested"}
        self.papers = [
            paper(
                "Storms on Jupiter", 2020, "Icarus", author=self.person, doi="10.1/a"
            ),
            paper(
                "Winds of Saturn", 2018, "icarus", author=self.guess, journal_id=uid()
            ),
            paper("Undated notes", None, None, tags=["draft"]),
        ]
        self.client = Mock()
        self.client.me.return_value = {"library_id": uid(), "write": True}
        self.client.papers.return_value = self.papers
        self.client.inventory.return_value = {
            "papers": 3,
            "indexed": 1,
            "processing": {self.papers[0]["id"]: "indexed"},
        }
        self.client.paper.side_effect = lambda key: next(
            p for p in self.papers if p["id"] == key
        )
        self.client.citations.return_value = [
            {"citing": self.papers[0]["id"], "cited": self.papers[1]["id"]}
        ]
        self.client.bylines.return_value = [
            {"source": "zotero", "position": 1, "contributor": {"name": "A. Writer"}}
        ]
        self.client.events.return_value = [
            {"action": "saved", "created_at": "2026-01-01T00:00:00Z"}
        ]
        self.client.current_parse.side_effect = LibraryError(404, "No parse")
        self.client.health.return_value = {"status": "ok", "pending_jobs": 0}
        self.shelf = Shelf(self.client)
        # The real client's signatures are enforced on every curator call.
        self.curator = create_autospec(Library, instance=True)
        self.desk = Desk(self.curator)

    def serve(self, **options):
        server = self.stack.enter_context(website.server(Mock(), None, **options))
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.stack.callback(thread.join)
        self.stack.callback(server.shutdown)
        self.http = server
        return server.prefix

    def request(self, path, status=200, data=None):
        with closing(HTTPConnection(*self.http.server_address, timeout=3)) as conn:
            conn.request(
                "GET" if data is None else "POST",
                path,
                headers={
                    "Origin": "http://" + self.http.authority,
                    "Content-Type": "application/json",
                },
                body=None if data is None else json.dumps(data),
            )
            response = conn.getresponse()
            self.assertEqual(response.status, status)
            return json.loads(response.read())

    def test_works_filter_count_and_page_from_one_library_read(self):
        found = self.shelf.works({})
        self.assertEqual((found["total"], found["library"]), (3, 3))
        self.assertEqual(found["rows"][0]["state"], "indexed")
        self.assertNotIn("notes", found["rows"][0])
        self.assertEqual(found["collections"], ["Shelf"])

        def titles(**query):
            return [r["title"] for r in self.shelf.works(query)["rows"]]

        self.assertEqual(titles(text="jupiter writer"), ["Storms on Jupiter"])
        self.assertEqual(titles(year_from=2019), ["Storms on Jupiter"])
        self.assertEqual(
            titles(journal="Icarus"), ["Storms on Jupiter", "Winds of Saturn"]
        )
        self.assertEqual(titles(tag="draft"), ["Undated notes"])
        self.assertEqual(titles(state="none"), ["Winds of Saturn", "Undated notes"])
        # A suggested link is not an author of the paper.
        self.assertEqual(titles(author=self.person["id"]), ["Storms on Jupiter"])
        self.assertEqual(titles(author=self.guess["id"]), [])
        self.assertEqual(self.client.papers.call_count, 1)
        with self.assertRaises(ValueError):
            self.shelf.works({"offset": -1})

    def test_authors_are_confirmed_people_and_a_journal_is_listed_once(self):
        people = self.shelf.authors({})
        self.assertEqual(
            [(p["id"], p["papers"], p["first"]) for p in people],
            [(self.person["id"], 1, 2020)],
        )
        self.assertEqual(
            self.shelf.journals({}), [{"id": "Icarus", "name": "Icarus", "papers": 2}]
        )
        self.assertEqual(self.shelf.overview({})["journals"], 1)

    def test_work_record_and_edits_need_a_writable_account(self):
        first = self.papers[0]
        record = self.shelf.work({"id": first["id"]})
        self.assertEqual(record["notes"], "private note")
        self.assertEqual(
            record["cites"],
            [{"id": self.papers[1]["id"], "title": "Winds of Saturn", "year": 2018}],
        )
        self.assertEqual(
            record["bylines"],
            [{"source": "zotero", "position": 1, "name": "A. Writer"}],
        )
        self.assertIsNone(record["parse"])
        self.assertTrue(record["write"])
        self.client.update_paper.return_value = {"revision": 4}
        edit = {"id": first["id"], "revision": 3, "tags": ["x"], "notes": "n"}
        self.assertEqual(self.shelf.edit(dict(edit)), {"revision": 4})
        self.client.update_paper.assert_called_once_with(
            first["id"], expected_revision=3, notes="n", tags=["x"]
        )
        self.assertEqual(self.client.papers.call_count, 1)
        self.shelf.works({})
        self.assertEqual(self.client.papers.call_count, 2)
        with self.assertRaises(ValueError):
            self.shelf.edit({"id": first["id"], "revision": 3})
        # The read-only agent credential of an account changes nothing.
        self.client.me.return_value = {"library_id": uid(), "write": False}
        for call, data in (
            (self.shelf.edit, edit),
            (self.shelf.remove, {"id": first["id"]}),
            (self.shelf.detach, {"source": uid()}),
            (self.shelf.save, {"doi": "10.1/b"}),
        ):
            with self.assertRaises(PermissionError):
                call(dict(data))
        self.client.remove_paper.assert_not_called()
        self.client.import_paper.assert_not_called()

    def test_catalogue_marks_saved_records(self):
        self.client.catalogue.return_value = [
            {"doi": "10.1/a", "title": "Storms"},
            {"doi": "10.1/z"},
        ]
        found = self.shelf.catalogue({"text": "storm"})
        self.assertEqual(
            [r["saved"] for r in found["rows"]], [self.papers[0]["id"], None]
        )
        self.client.catalogue_article.side_effect = LibraryError(404, "Unknown")
        self.assertEqual(self.shelf.catalogue({"doi": "10.1/q"})["rows"], [])

    def test_decisions_are_named_actions_with_the_revision_read(self):
        position, author = uid(), uid()
        self.desk.act(
            {
                "action": "position",
                "position": position,
                "status": "accepted",
                "revision": 2,
                "evidence": "CV",
            }
        )
        self.curator.decide_position.assert_called_once_with(
            position, "accepted", expected_revision=2, evidence="CV"
        )
        self.desk.act(
            {
                "action": "byline",
                "entry": position,
                "author": None,
                "revision": 1,
                "evidence": "x",
            }
        )
        self.curator.link_byline.assert_called_once_with(
            position, None, expected_revision=1, evidence="x"
        )
        self.desk.act(
            {
                "action": "author",
                "id": author,
                "revision": 5,
                "name": "N",
                "aliases": ["M", ""],
            }
        )
        self.curator.update_author.assert_called_once_with(
            {
                "id": author,
                "revision": 5,
                "name": "N",
                "orcid": None,
                "openalex_id": None,
                "aliases": ["M"],
            }
        )
        # The browser cannot name a client method, and a decision needs its evidence.
        for bad in (
            {"action": "remove_profile", "author": author},
            {"action": "_request", "path": "authors"},
            {
                "action": "position",
                "position": position,
                "status": "accepted",
                "revision": 2,
            },
            {
                "action": "position",
                "position": "../x",
                "status": "accepted",
                "revision": 2,
                "evidence": "e",
            },
        ):
            with self.assertRaises((KeyError, ValueError)):
                self.desk.act(bad)
        self.assertEqual(self.curator.decide_position.call_count, 1)

    def test_every_action_and_read_fits_the_client(self):
        a, b = uid(), uid()
        note = {"revision": 1, "evidence": "seen"}
        self.curator.authors.return_value = [{"id": a, "name": "N"}]
        self.curator.preview_correction.return_value = {
            "token": "t",
            "before": {},
            "after": {},
        }
        self.curator.profile_queue.return_value = []
        acts = {
            "position": {"position": a, "status": "rejected", **note},
            "identifier": {
                "scheme": "isni",
                "value": "1",
                "status": "accepted",
                **note,
            },
            "mentorship": {"mentorship": a, "status": "accepted", **note},
            "accept": {
                "author": a,
                "evidence": "e",
                "positions": [{"id": b, "expected_revision": 1}],
            },
            "acknowledge": {"author": a, "section": "education", "evidence": "e"},
            "add_position": {
                "author": a,
                "institution": "Caltech",
                "kind": "faculty",
                "evidence": "e",
                "start_year": 2020,
                "title": "",
            },
            "add_identifier": {
                "author": a,
                "scheme": "isni",
                "value": "1",
                "evidence": "e",
            },
            "add_source": {
                "author": a,
                "kind": "page",
                "locator": "https://example.org",
            },
            "source": {"source": a, "decision": "bind", "origin": "self", **note},
            "import_work": {"author": a, "work": "w1"},
            "unobtainable": {
                "author": a,
                "paper": b,
                "unobtainable": True,
                "evidence": "e",
            },
            "add_mentor": {
                "author": a,
                "mentor": b,
                "kind": "doctoral_advisor",
                "evidence": "e",
            },
            "authorship": {
                "paper": b,
                "author": a,
                "status": "confirmed",
                "revision": 0,
            },
            "byline": {"entry": b, "author": a, **note},
            "discover": {"author": a, "provider": "local"},
            "start_run": {"author": a},
            "advance_run": {"run": b, "step": 2},
            "cancel_run": {"run": b},
            "author": {"name": "New Person", "orcid": "0000-0002-1825-0097"},
            "preview_correction": {
                "request": {"action": "merge", "source": a, "target": b}
            },
            "apply_correction": {"token": "t", "evidence": "e"},
            "removal": {"author": a, "removed": True, "name": "N", "evidence": "e"},
            "article": {
                "record": {
                    "doi": "10.1/a",
                    "title": "T",
                    "evidence": "e",
                    "expected_revision": 0,
                }
            },
        }
        self.assertEqual(set(acts), set(_ACTS))
        for action, fields in acts.items():
            with self.subTest(action=action):
                self.desk.act({"action": action, **fields})
        self.curator.add_position.assert_called_once_with(
            a, "Caltech", "faculty", evidence="e", start_year=2020
        )
        self.curator.create_author.assert_called_once_with(
            "New Person", orcid="0000-0002-1825-0097", openalex_id=None, aliases=[]
        )
        reads = {
            "queue": {},
            "people": {},
            "person": {"author": a},
            "run": {"run": b},
            "paper": {"paper": b},
            "candidates": {"entry": b},
            "identity": {"author": a},
            "trajectory": {"author": a},
            "article": {"doi": "10.1/a"},
        }
        self.assertEqual(set(reads), set(_READS))
        for what, fields in reads.items():
            with self.subTest(read=what):
                self.desk.read({"what": what, **fields})

    def test_removal_needs_the_typed_name_and_a_correction_needs_its_preview(self):
        author = uid()
        self.curator.authors.return_value = [{"id": author, "name": "A. Writer"}]
        removal = {
            "action": "removal",
            "author": author,
            "removed": True,
            "evidence": "request",
        }
        with self.assertRaises(ValueError):
            self.desk.act({**removal, "name": "a. writer"})
        self.curator.remove_profile.assert_not_called()
        self.desk.act({**removal, "name": "A. Writer"})
        self.curator.remove_profile.assert_called_once_with(author, evidence="request")
        self.desk.act(
            {
                "action": "removal",
                "author": author,
                "removed": False,
                "evidence": "again",
            }
        )
        self.curator.restore_profile.assert_called_once_with(author, evidence="again")

        preview = {
            "token": "t",
            "request": {"action": "merge"},
            "before": {},
            "after": {},
        }
        self.curator.preview_correction.return_value = preview
        request = {"action": "merge", "source": author, "target": uid()}
        shown = self.desk.act({"action": "preview_correction", "request": request})
        self.assertEqual(shown, {"token": "t", "before": {}, "after": {}})
        with self.assertRaises(LibraryError):
            self.desk.act(
                {"action": "apply_correction", "token": "other", "evidence": "e"}
            )
        self.desk.act({"action": "apply_correction", "token": "t", "evidence": "e"})
        self.curator.apply_correction.assert_called_once_with(preview, evidence="e")
        with self.assertRaises(LibraryError):
            self.desk.act({"action": "apply_correction", "token": "t", "evidence": "e"})

    def test_person_page_survives_a_part_the_service_refuses(self):
        author = uid()
        self.curator.profile.return_value = {"author": {"id": author}}
        self.curator.lineage.side_effect = LibraryError(409, "Profile removed")
        self.curator.profile_queue.return_value = [
            {"author": {"id": author}, "run": {"id": uid()}}
        ]
        self.curator.profile_run.return_value = {"state": "complete"}
        page = self.desk.read({"what": "person", "author": author})
        self.assertIsNone(page["lineage"])
        self.assertEqual(page["run"], {"state": "complete"})
        self.assertEqual(page["profile"], {"author": {"id": author}})
        with self.assertRaises(KeyError):
            self.desk.read({"what": "events", "author": author})

    def test_routes_follow_the_credentials_of_the_web_process(self):
        prefix = self.serve(shelf=self.shelf, status=Status(self.client))
        session = self.request(prefix + "session")
        self.assertEqual((session["library"], session["curator"]), (True, False))
        self.assertEqual(
            self.request(prefix + "works", 200, {"text": "saturn"})["total"], 1
        )
        self.assertEqual(self.request(prefix + "overview")["authors"], 1)
        self.request(prefix + "works", 404)
        self.request(prefix + "curate/read", 404, {"what": "queue"})
        self.request(
            prefix + "curate/act", 404, {"action": "start_run", "author": uid()}
        )
        self.request("/works", 404, {})
        status = self.request(prefix + "manage")
        self.assertEqual(status["library"], {"papers": 3, "indexed": 1})
        self.assertIsNone(status["shared"])
        self.assertFalse(status["encoder"])

    def test_curator_routes_return_the_reason_for_a_refused_decision(self):
        prefix = self.serve(
            shelf=self.shelf, desk=self.desk, status=Status(self.client, self.desk)
        )
        self.assertTrue(self.request(prefix + "session")["curator"])
        self.curator.profile_queue.return_value = []
        self.assertEqual(
            self.request(prefix + "curate/read", 200, {"what": "queue"}), []
        )
        self.curator.decide_position.side_effect = LibraryError(
            409, "The position changed"
        )
        decision = {
            "action": "position",
            "position": uid(),
            "status": "accepted",
            "revision": 1,
            "evidence": "e",
        }
        self.assertEqual(
            self.request(prefix + "curate/act", 409, decision),
            {"error": "The position changed"},
        )
        self.assertEqual(
            self.request(prefix + "curate/act", 400, {"action": "unknown"}),
            {"error": "Bad Request"},
        )
        self.curator.health.return_value = {"status": "ok", "pending_jobs": 0}
        self.curator.inventory.return_value = {
            "papers": 9,
            "next_steps": ["Review bylines"],
        }
        shared = self.request(prefix + "manage")["shared"]
        self.assertEqual(shared["inventory"], {"papers": 9})
        self.assertEqual(shared["next_steps"], ["Review bylines"])
        for name in ("curate.js", "site.js"):
            with closing(HTTPConnection(*self.http.server_address, timeout=3)) as conn:
                conn.request("GET", prefix + name)
                self.assertEqual(conn.getresponse().status, 200)


if __name__ == "__main__":
    unittest.main()
