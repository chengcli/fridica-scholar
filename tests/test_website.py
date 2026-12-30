"""Exercise both website scopes without credentials, external providers or a GPU."""

import io
import json
import shlex
import sys
import tempfile
import unittest
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from unittest.mock import Mock
from uuid import uuid4

from fridica_scholar import Library, LibraryError, review_http, website, zotero
from fridica_scholar.query_encoder import PipeEncoder
from fridica_scholar.web_progress import Companion, Dashboard, current
from fridica_scholar.web_search import Catalogue, _short


def uid():
    return str(uuid4())


class WebsiteTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory())) / zotero.JOBS
        self.folder.mkdir()
        self.item, self.parse, self.library = uid(), uid(), uid()
        self.client = Mock()
        self.client.me.return_value = {"library_id": self.library, "write": False}
        self.paper = {
            "id": self.item,
            "article_id": uid(),
            "doi": "10.1234/test",
            "title": "Paper",
            "notes": "private note",
            "external_items": [],
        }
        self.client.paper.return_value = self.paper
        self.client.papers.return_value = [self.paper]
        self.client.current_parse.return_value = self.parse
        self.client.parsed_document.return_value = {
            "pages": [
                {
                    "number": 1,
                    "width_pt": 100,
                    "height_pt": 120,
                    "blocks": [
                        {
                            "id": "p1b1",
                            "bbox_pt": [0, 0, 90, 40],
                            "content": {"kind": "text", "text": "Actual passage."},
                        }
                    ],
                }
            ]
        }
        self.region = {
            "unit_id": "p1b1",
            "page": 1,
            "parse_id": self.parse,
            "kind": "text",
            "excerpt": "Actual passage.",
        }
        self.hit = {
            "paper_id": self.item,
            "doi": self.paper["doi"],
            "title": "Paper",
            "score": 0.02,
            "match_type": "hybrid",
            "evidence": [self.region],
        }
        self.client.search.return_value = {"results": [self.hit]}
        self.grants = self.folder / "grants.json"
        self.rule = {"parse_id": self.parse, "approval": "permitted"}
        self.grant = {"library_id": self.library, "editions": {self.paper["doi"]: self.rule}}
        self.grants.write_text(json.dumps(self.grant))
        self.guest = Catalogue(self.client, None, publication=self.grants)
        self.private = Catalogue(self.client, None)

    def serve(self, context):
        server = self.stack.enter_context(context)
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.stack.callback(thread.join)
        self.stack.callback(server.shutdown)
        return server

    def request(self, path, status=200, data=None, origin=None):
        with closing(HTTPConnection(*self.http.server_address, timeout=3)) as conn:
            headers = {
                "Origin": origin or "http://" + self.http.authority,
                "Content-Type": "application/json",
            }
            conn.request(
                "GET" if data is None else "POST",
                path,
                headers=headers,
                body=None if data is None else json.dumps(data),
            )
            response = conn.getresponse()
            self.assertEqual(response.status, status)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
            return response.read()

    def test_local_assets_and_review_actions(self):
        app = Mock()
        app.get.return_value = ("application/json", b'{"items":[]}')
        app.post.return_value = {"ok": True}
        self.serve(review_http.server(self.folder, app))
        dash = Dashboard(self.client, Companion(self.folder))
        self.http = self.serve(website.server(self.private, dash))
        prefix = self.http.prefix
        self.request("/", 404)
        self.request("/dashboard", 404)
        self.assertIn(b"Search papers", self.request(prefix))
        self.assertIn(b"function draw", self.request(prefix + "site.js"))
        self.assertIn(b"header", self.request(prefix + "site.css"))
        self.assertIn(b"items", self.request(prefix + "review/items"))
        self.request(prefix + "review/../items", 404)
        action = {"decision": "approve", "id": "test", "version": "0", "note": "checked"}
        self.request(prefix + "review/decision", 403, action, "https://bad.example")
        app.post.assert_not_called()
        self.request(prefix + "review/decision", 200, action)
        app.post.assert_called_once_with("/decision", action)

    def test_review_table_edit_through_site_survives_restart_and_uploads_once(self):
        if __package__:
            from .test_review_index import RepairIndexTests
        else:
            from test_review_index import RepairIndexTests

        fixture = RepairIndexTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        article = fixture.paper
        page = article.doc["pages"][0]
        page["blocks"][4]["issues"] = []
        page["blocks"][5]["content"]["cells"][4]["text"] = None
        article.flag("unreadable", index=5)
        task = article.escalate()
        self.assertEqual(task["group"], "human")
        companion = Companion(fixture.folder)
        self.serve(review_http.server(fixture.folder, article.app))
        self.client.inventory.return_value = {"papers": 1}
        self.http = self.serve(website.server(self.private, Dashboard(self.client, companion)))
        prefix = self.http.prefix
        decision = {
            "id": task["id"],
            "version": task["version"],
            "decision": "approve",
            "note": "verified",
            "edit": {"p1b6:r2c2": "35"},
        }
        self.request(prefix + "review/decision", data=decision)
        self.request(prefix + "review/decision", 400, decision)
        report = json.loads(self.request(prefix + "dashboard"))
        self.assertEqual(report["decisions"][0]["edits"], 1)
        fixture.request.return_value = {"id": self.parse, "ready": True}
        article.load(index_repairs=[fixture.batch])
        app = article.app
        job = app._recover(*app._next())
        self.assertEqual(fixture.uploads(), 1)
        data = fixture.request.call_args.args[2]
        status = {
            **fixture.source,
            "parse_id": self.parse,
            "source_sha256": fixture.digest,
            "manifest_sha256": data["receipt"]["manifest_sha256"],
            "embedding_ready": True,
        }
        fixture.request.side_effect = [ConnectionError(), status]
        self.assertFalse(app.indexer.poll())
        self.assertTrue(app.indexer.poll())
        self.assertEqual(fixture.uploads(), 1)
        self.assertEqual(json.loads((job / "indexed.json").read_text())["parse_id"], self.parse)

    def test_public_preview_scopes_and_revocation(self):
        self.http = self.serve(website.server(self.private, Mock(), public=self.guest))
        self.request("/review/items", 404)
        self.request("/dashboard", 404)
        self.assertFalse(json.loads(self.request("/session"))["dashboard"])
        raw = self.request("/search", data={"query": "test"})
        for private in ("private note", self.item, self.parse):
            self.assertNotIn(private, raw.decode())
        ticket = {"ticket": json.loads(raw)["hits"][0]["regions"][0]["ticket"]}
        self.request("/evidence", 403, {"ticket": "guess"})
        self.request("/image", 404, ticket)
        self.request("/figure", 403, ticket)
        self.client.rendered_page.assert_not_called()
        self.assertEqual(
            json.loads(self.request("/evidence", data=ticket))["text"], "Actual passage."
        )
        self.grant["editions"].clear()
        self.grants.write_text(json.dumps(self.grant))
        self.request("/evidence", 403, ticket)
        self.request("/search", 403, {"query": "test"})
        self.client.search.assert_called_once()

    def test_excerpts_use_stored_cells_and_only_send_the_figure_rectangle(self):
        from fridica_scholar.embedding import crop_block
        from PIL import Image

        folder = Path(__file__).resolve().parents[1] / "docs/p4/example/out"
        doc = json.loads((folder / "document.json").read_text())
        self.client.parsed_document.return_value = doc
        self.http = self.serve(website.server(self.private, Mock()))
        prefix = self.http.prefix
        key = {"item": self.item, "parse": self.parse, "page": 1}

        def read(unit):
            return json.loads(
                self.request(prefix + "evidence", data=dict(key, unit=unit, browse=True))
            )

        paragraph = read("p1b3")
        self.assertEqual(paragraph["text"], doc["pages"][0]["blocks"][2]["content"]["text"])
        self.assertEqual([b["unit"] for b in paragraph["visuals"]], ["p1b5", "p1b6"])
        table = read("p1b6")
        self.assertEqual(table["cells"], doc["pages"][0]["blocks"][5]["content"]["cells"])
        self.assertEqual(table["cells"][8]["text"], "0.65")
        self.assertTrue(read("page:1")["page_match"])
        self.request(prefix + "figure", 400, dict(key, unit="p1b3"))
        self.request(prefix + "figure", 400, dict(key, unit="p1b6"))
        self.request(prefix + "image", 404, dict(key, unit="p1b5"))
        self.client.rendered_page.assert_not_called()
        original = (folder / "pages/0001.png").read_bytes()
        self.client.rendered_page.return_value = original
        png = self.request(prefix + "figure", data=dict(key, unit="p1b5"))
        page = doc["pages"][0]
        expected = crop_block(original, page, page["blocks"][4])
        with Image.open(io.BytesIO(png)) as crop:
            self.assertEqual(crop.size, expected.size)
            self.assertEqual(crop.tobytes(), expected.tobytes())
            self.assertLess(crop.height, page["raster"]["height_px"])
        self.client.rendered_page.return_value = original + b"changed"
        self.request(prefix + "figure", 400, dict(key, unit="p1b5"))

    def test_public_figure_permission_is_specific_to_the_matched_block(self):
        folder = Path(__file__).resolve().parents[1] / "docs/p4/example/out"
        self.client.parsed_document.return_value = json.loads(
            (folder / "document.json").read_text()
        )
        self.client.rendered_page.return_value = (folder / "pages/0001.png").read_bytes()
        self.region.update(kind="figure", unit_id="p1b5")
        self.http = self.serve(website.server(self.private, Mock(), public=self.guest))
        result = json.loads(self.request("/search", data={"query": "chart"}))
        ticket = {"ticket": result["hits"][0]["regions"][0]["ticket"], "browse": True}
        block = json.loads(self.request("/evidence", data=ticket))
        self.assertNotIn("visuals", block)
        self.assertFalse(block["show_figure"])
        self.request("/figure", 403, ticket)
        self.rule["figures"] = True
        self.grants.write_text(json.dumps(self.grant))
        self.assertTrue(self.request("/figure", data=ticket).startswith(b"\x89PNG"))
        self.client.current_parse.return_value = uid()
        self.request("/figure", 403, ticket)
        self.client.rendered_page.assert_called_once_with(self.parse, 1)

    def test_preflight_checks_every_paper_and_account(self):
        self.client.papers.return_value.append({**self.paper, "doi": "10.1000/hidden"})
        with self.assertRaises(PermissionError):
            self.guest.search("title")
        self.client.me.return_value["write"] = True
        with self.assertRaises(PermissionError):
            self.guest.search("title")
        self.client.search.assert_not_called()

    def test_ranking_and_quotes(self):
        self.client.search.return_value = {
            "results": [
                self.hit,
                dict(
                    self.hit,
                    title="Visual",
                    evidence=[dict(self.region, kind="figure", excerpt="Do not quote")],
                ),
            ],
            "fallback": "encoder_unavailable",
        }
        result = self.private.search("question")
        self.assertTrue(result["fallback"])
        self.assertEqual([r["title"] for r in result["hits"]], ["Paper", "Visual"])
        self.assertEqual(result["hits"][1]["regions"][0]["excerpt"], "")
        self.region["attributes"] = [{"name": "sign", "status": "inferred"}]
        self.assertFalse(self.private.search("test")["hits"][0]["regions"][0]["excerpt"])
        quote = "Unrelated words. " * 50 + "vortex location " + "extra text " * 40
        text = _short(quote, "vortex")
        self.assertIn("vortex", text)
        self.assertIn(text.strip("…"), quote)

    def test_stale_revision(self):
        self.client.current_parse.side_effect = [self.parse, uid()]
        with self.assertRaises(LibraryError) as error:
            self.private.evidence(self.item, self.parse, 1, "p1b1")
        self.assertEqual(error.exception.status, 409)

    def test_author_index_and_private_research_history_require_confirmed_ids(self):
        author, other, journal = uid(), uid(), uid()
        self.paper.update(
            contributors=[{"name": "A. Lee"}, {"name": "A. Lee"}],
            authors=[
                {"name": "A. Lee", "id": author, "status": "confirmed", "orcid": "0000"},
                {"name": "A. Lee", "id": other, "status": "suggested"},
            ],
            journal_id=journal, journal="Example Journal", year=2025,
        )
        self.http = self.serve(website.server(self.private, Mock(), public=self.guest))
        prefix = self.http.prefix
        result = json.loads(self.request(prefix + "search", data={"query": "test"}))
        hit = result["hits"][0]
        self.assertEqual(hit["authors"], ["A. Lee", "A. Lee"])
        self.assertEqual([p["id"] for p in hit["profiles"]], [author])
        self.assertEqual(hit["journal_id"], journal)
        self.request("/study", 404, {"author": author})
        self.request(prefix + "study", 400, {"author": author, "offset": -1})
        timeline = json.loads(self.request(prefix + "study", data={"author": author}))
        self.client.papers.assert_called_once_with(author_ids=[author], offset=0, limit=21)
        self.assertEqual(timeline["papers"][0]["year"], 2025)
        self.assertNotIn("notes", timeline["papers"][0])
        self.request(prefix + "study", 409, {"author": other})
        self.client.papers.return_value = [self.paper] * 21
        self.assertEqual(self.private.study(author, 20)["next"], 40)

    def test_private_profile_sends_career_facts_without_curator_fields(self):
        author, link, student = uid(), uid(), uid()
        post = {
            "id": uid(), "author_id": author, "revision": 3, "evidence": "Private curator note",
            "institution": {"id": uid(), "name": "University of Example", "ror": "00jmfr291"},
            "kind": "faculty", "title": "Associate Professor", "start_year": 2019,
            "current_as_of": "2026-11-30", "status": "accepted", "source": "position",
        }
        self.client.profile.return_value = {
            "author": {"id": author, "name": "Mira Chen"},
            "identifiers": [{"scheme": "orcid", "value": "0000", "status": "accepted", "evidence": "x"}],
            "current": post,
            "positions": [post],
            "reported_institutions": [],
            "publications": {"confirmed": 2, "first_year": 2016, "last_year": 2021, "by_year": []},
            "lineage": {
                "mentors": [{"id": link, "kind": "doctoral_advisor", "status": "accepted",
                             "person": {"name": "Ruth Okafor"},
                             "training": {"position_id": uid(), "institution": "Example Tech",
                                          "start_year": 2006, "end_year": 2011,
                                          "status": "accepted"}}],
                "trainees": [{"id": uid(), "kind": "postdoctoral_mentor", "status": "corroborated",
                              "person": {"id": student, "name": "Sam Park", "orcid": "1"},
                              "training": None}],
            },
            "sections": [
                {"section": "employment", "state": "current", "checked_at": "2026-11-30",
                 "reason": "acknowledged: Curator note", "detail": {"accepted": 1}},
            ],
        }
        self.http = self.serve(website.server(self.private, Mock(), public=self.guest))
        prefix = self.http.prefix
        self.request("/profile", 404, {"author": author})
        self.request(prefix + "profile", 400, {"author": "not a uuid"})
        raw = self.request(prefix + "profile", data={"author": author})
        card = json.loads(raw)
        self.client.profile.assert_called_once_with(author)
        self.assertEqual(card["current"]["institution"], "University of Example")
        self.assertEqual(card["positions"][0]["ror"], "00jmfr291")
        self.assertEqual(card["publications"], {"confirmed": 2, "first_year": 2016, "last_year": 2021})
        self.assertEqual(
            card["sections"],
            [{"section": "employment", "state": "current", "checked_at": "2026-11-30"}],
        )
        # A mentor outside this library is a name. A listed student can be selected.
        self.assertEqual(
            card["lineage"],
            {"mentors": [{"name": "Ruth Okafor", "id": None, "kind": "doctoral_advisor",
                          "status": "accepted", "year": 2011, "institution": "Example Tech"}],
             "trainees": [{"name": "Sam Park", "id": student, "kind": "postdoctoral_mentor",
                           "status": "corroborated", "year": None, "institution": None}]},
        )  # fmt: skip
        for private in (b"Private curator note", b"revision", post["id"].encode(), b"Curator note",
                        link.encode(), b"position_id"):
            self.assertNotIn(private, raw)
        # An unknown author or an older service has no card. Other failures surface.
        self.client.profile.side_effect = LibraryError(403, "Forbidden")
        self.assertEqual(self.request(prefix + "profile", data={"author": author}), b"null")
        self.client.profile.side_effect = LibraryError(409, "Changed")
        self.request(prefix + "profile", 409, {"author": author})
        with self.assertRaises(PermissionError):
            self.guest.profile(author)

    def test_dashboard_shows_profile_progress_only_through_a_curator_connection(self):
        self.client.me.return_value = {"library_id": self.library}
        self.client.inventory.return_value = {}
        self.client.papers.return_value = []
        self.assertIsNone(Dashboard(self.client, None).read()["profiles"])
        curator = Mock()
        run = {"id": uid(), "state": "paused", "reason": "budget", "step": 2, "requests": 20,
               "updated_at": "2026-12-30T00:00:00Z"}
        curator.profile_queue.return_value = [
            {
                "author": {"id": uid(), "name": "Mira Chen", "orcid": "0000-0002-1825-0097"},
                "sections": {"employment": "review", "identity": "current"},
                "waiting": {"corroborated": 1, "reported": 2, "conflicting": 0, "identifiers": 1},
                "run": run,
            },
            {"author": {"id": uid(), "name": "A. Lee", "orcid": None}, "sections": None,
             "waiting": {"corroborated": 0, "reported": 0, "conflicting": 0, "identifiers": 0},
             "run": None},
        ]
        dash = Dashboard(self.client, None, curator)
        first, second = dash.read()["profiles"]
        self.assertEqual(
            first,
            {
                "name": "Mira Chen",
                "orcid": "0000-0002-1825-0097",
                "sections": [
                    ["identity", "current"], ["sources", "empty"], ["employment", "review"],
                    ["education", "empty"], ["publications", "empty"], ["corpus", "empty"],
                    ["lineage", "empty"],
                ],
                "waiting": {"corroborated": 1, "reported": 2, "conflicting": 0, "identifiers": 1},
                "run": {"state": "paused", "reason": "budget", "step": 2, "requests": 20},
            },
        )
        self.assertIsNone(second["run"])
        # A short cache keeps the five-second refresh from querying every time.
        dash.read()
        curator.profile_queue.assert_called_once()
        # A lost curator connection hides the panel and leaves the rest working.
        dash.profiles_until = 0
        curator.profile_queue.side_effect = LibraryError(503, "Unavailable")
        self.assertIsNone(dash.read()["profiles"])

    def test_profile_client(self):
        library = Library(token="fixture")
        library._request = Mock()
        library.profile(self.item)
        library._request.assert_called_with("GET", f"authors/{self.item}/profile")
        library.decide_identifier(
            "google_scholar", "abcDEF123_-x", "accepted", expected_revision=1, evidence="Seen"
        )
        library._request.assert_called_with(
            "PUT",
            "identifiers/google_scholar/abcDEF123_-x",
            {"status": "accepted", "expected_revision": 1, "evidence": "Seen"},
        )
        library.start_profile_run(self.item, sources=["orcid"], requests=5)
        library._request.assert_called_with(
            "POST", f"authors/{self.item}/profile-runs", {"sources": ["orcid"], "requests": 5}
        )
        library.advance_profile_run(self.item, 2)
        library._request.assert_called_with("POST", f"profile-runs/{self.item}", {"step": 2})
        library.cancel_profile_run(self.item)
        library._request.assert_called_with("POST", f"profile-runs/{self.item}", "cancel")
        library.accept_profile_facts(
            self.item, evidence="Agree", positions=[{"id": self.item, "expected_revision": 1}]
        )
        library._request.assert_called_with(
            "POST",
            f"authors/{self.item}/profile-facts",
            {"positions": [{"id": self.item, "expected_revision": 1}], "identifiers": [],
             "evidence": "Agree"},
        )
        library.add_position(self.item, "Example Tech", "doctoral", evidence="Thesis", end_year=2011)
        path, body = library._request.call_args.args[1:]
        self.assertEqual(path, f"authors/{self.item}/positions")
        self.assertEqual((body["kind"], body["end_year"], body["start_year"]), ("doctoral", 2011, None))
        library.decide_position(self.parse, "rejected", expected_revision=2, evidence="Namesake")
        library._request.assert_called_with(
            "PUT", f"positions/{self.parse}",
            {"status": "rejected", "expected_revision": 2, "evidence": "Namesake"},
        )
        library.add_identifier(self.item, "mgp", "12345", evidence="Genealogy page")
        library._request.assert_called_with(
            "POST", f"authors/{self.item}/identifiers",
            {"scheme": "mgp", "value": "12345", "evidence": "Genealogy page"},
        )

    def test_evidence_is_ranked_bounded_and_specific_to_the_query(self):
        self.hit["evidence"] = [
            self.region,
            dict(self.region, unit_id="p1b2", excerpt="Another passage"),
            dict(self.region, unit_id="p1b3", kind="figure", caption="Jupiter ammonia"),
            dict(self.region, unit_id="p1b4", kind="table", caption="Unrelated"),
            dict(self.region, unit_id="page:1", kind="page"),
        ]
        regions = self.private.search("Jupiter ammonia")["hits"][0]["regions"]
        self.assertEqual([r["unit"] for r in regions], ["p1b1", "p1b3"])
        self.hit["evidence"][3]["caption"] = "Jupiter ammonia values"
        public = self.guest.search("Jupiter ammonia")["hits"][0]["regions"]
        self.assertEqual([r["kind"] for r in public], ["text", "figure", "table"])
        self.assertTrue(all("ticket" in r and "parse" not in r for r in public))

    def test_dashboard_reconciles_without_overwriting_review(self):
        key = "zotero://select/library/items/X"
        paper = {**self.paper, "collections": ["Earth"]}
        library = {key: paper}
        task = {"id": "case", "zotero": key, "group": "human", "title": "Paper"}
        batch = {"state": "running", "items": [{"zotero": key, "status": "parsing"}]}
        rows = current([batch], library, [task], {key: (1, True)}, {self.item: "indexed"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["group"], "human")
        self.assertEqual(batch["items"][0]["status"], "parsing")
        self.assertNotIn("zotero", batch["items"][0])
        self.assertEqual(current([], library, [], {key: (1, True)}, {}), [])
        self.assertEqual(current([], library, [], {key: (1, True)}, None)[0]["status"], "indexed")

    def test_encoder_uses_persistent_process(self):
        command = shlex.join(
            [sys.executable, "-m", "fridica_scholar", "query-encoder", "--model", "baseline"]
        )
        with closing(PipeEncoder(command)) as encoder:
            vector = encoder.query("hello\nworld")
            proc = encoder.process
            self.assertEqual(len(vector), encoder.profile["dimensions"])
            self.assertEqual(vector, encoder.query("hello\nworld"))
            self.assertIs(encoder.process, proc)
        self.assertIsNotNone(proc.poll())

    def test_discovery_client(self):
        library = Library(token="fixture")
        library._request = Mock()
        run = uid()
        library.start_scan(self.item, works_pages=0)
        library._request.assert_called_with(
            "POST", f"authors/{self.item}/scans", {"works_pages": 0}
        )
        library.scan(run)
        library._request.assert_called_with("GET", f"discovery-runs/{run}")
        library.advance_scan(run, 3)
        library._request.assert_called_with("POST", f"discovery-runs/{run}", {"step": 3})
        library.cancel_scan(run)
        library._request.assert_called_with("POST", f"discovery-runs/{run}", "cancel")
