import json
import os
import secrets
import shutil
import subprocess
import tempfile
import unittest
import uuid
from datetime import date
from email.message import Message
from pathlib import Path
from unittest import mock

from fridica_scholar import Library, article, profile_cli, semantic
from fridica_scholar import profile_fetch as pf
from fridica_scholar import profile_sources as ps
from fridica_scholar.semantic import SemanticLibrary

if __package__:
    from .test_service import ServiceFixture
else:
    from test_service import ServiceFixture

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/p4/example"
PDF = (EXAMPLE / "input.pdf").read_bytes()
AUTHOR = "11111111-1111-4111-8111-111111111111"
PAPER = "22222222-2222-4222-8222-222222222222"
TODAY = date(2026, 12, 30)
try:
    import pymupdf
except ImportError:
    pymupdf = None


def work(number=1, **changes):
    listed = {
        "id": f"00000000-0000-4000-8000-{number:012d}",
        "state": "missing",
        "ids": {"doi": f"10.1234/clouds.{number}"},
        "title": "Cloud cover by latitude",
        "year": 2024,
        "venue": "Journal of Examples",
        "open_access": None,
        "sources": ["orcid"],
        "papers": [],
    }
    return {**listed, **changes}


class Db:
    def __init__(self, works, paper=PAPER):
        self.works, self.paper = works, paper
        self.papers, self.linked = [], []

    def profile(self, author):
        return {
            "author": {"id": author, "name": "Mira Chen", "orcid": None, "aliases": []}
        }

    def known_works(self, author):
        return {"author_id": author, "summary": None, "works": self.works}

    def import_paper(self, paper):
        self.papers.append(paper)
        return {"id": PAPER}

    def import_known_work(self, author, entry):
        self.linked.append((author, entry))
        return {"paper_id": self.paper}


class Content:
    def __init__(self):
        self.uploads = []

    def upload(self, bundle, source, *, pdf, expected_sha256):
        self.uploads.append((source, Path(pdf).read_bytes(), expected_sha256))
        return {"id": "parse-1", "paper_id": source["paper_id"], "ready": False}


class Account:
    """A personal account. It saves the reference, then the catalogue plans the parse."""

    private = True

    def __init__(self, status="embedding"):
        self.status, self.saved, self.offered = status, [], []

    def import_paper(self, paper):
        self.saved.append(paper)
        return {"id": "entry-1"}

    def import_pdf(self, pdf, bundle, source, *, allow_provider):
        self.offered.append((source, Path(pdf).read_bytes(), allow_provider))
        return {"status": self.status, "parse_id": "parse-9"}


class Found:
    """A finder that offers one address for each work that has an open copy."""

    def __init__(self, *numbers):
        self.open, self.asked, self.closed = numbers, [], set()

    def services(self):
        return ["test"]

    def candidates(self, listed):
        self.asked.append(listed["ids"].get("doi"))
        if (pf.doi_of(listed) or "").endswith(tuple(str(n) for n in self.open)):
            yield "test", "https://example.org/paper.pdf"


def parsed(source, output, **_):
    shutil.copytree(EXAMPLE, output)


def headers(media):
    message = Message()
    message["Content-Type"] = media
    return message


class LookupTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(pf, "_pace")
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_work_is_indexed_by_its_doi_or_its_arxiv_doi(self):
        self.assertEqual(pf.doi_of(work(ids={"doi": "10.1234/ABC"})), "10.1234/abc")
        self.assertEqual(
            pf.doi_of(work(ids={"arxiv": "2101.01234"})), "10.48550/arxiv.2101.01234"
        )
        self.assertIsNone(pf.doi_of(work(ids={"bibcode": "2024Icar..400....1C"})))
        self.assertIsNone(pf.doi_of(work(ids={"arxiv": "../x"})))
        self.assertEqual(pf.key_of(work(ids={"doi": "10.1234/ABC"})), "doi:10.1234/abc")

    def test_a_pdf_must_print_the_title_or_an_identifier(self):
        page = "Example Letters\nCloud cover by lati-\ntude\nMira Chen\nAbstract"
        self.assertTrue(pf.shows(work(), page))
        self.assertTrue(pf.shows(work(title="<i>Cloud</i> cover by latitude"), page))
        self.assertFalse(pf.shows(work(title="Deep winds on Saturn"), page))
        # A short title is found by chance. An identifier is not.
        self.assertFalse(pf.shows(work(title="Cloud cover"), page))
        self.assertTrue(pf.shows(work(title="Other"), "doi: 10.1234/\nclouds.1"))
        self.assertTrue(
            pf.shows(
                work(title="Other", ids={"arxiv": "2101.01234"}), "arXiv:2101.01234v2"
            )
        )

    def test_only_open_copies_are_offered_and_each_service_gets_only_its_credential(
        self,
    ):
        seen = []

        def get(url, timeout, limit, sent=None):
            seen.append((url, sent))
            if "unpaywall" in url:
                record = {
                    "is_oa": True,
                    "best_oa_location": {
                        "url_for_pdf": "https://repo.example.edu/a.pdf"
                    },
                    "oa_locations": [
                        {"url_for_pdf": None, "url": "https://repo.example.edu/a"}
                    ],
                }
            elif "semanticscholar" in url:
                record = {
                    "externalIds": {"ArXiv": "2101.01234"},
                    "isOpenAccess": "closed" not in url,
                    "openAccessPdf": {
                        "url": "https://repo.example.org/s2.pdf",
                        "status": "GREEN",
                    },
                }
            else:
                record = {
                    "response": {
                        "docs": [
                            {
                                "bibcode": "2024JEx....1....1C",
                                "identifier": ["arXiv:2101.01234", "10.1234/clouds.1"],
                                "esources": ["PUB_PDF", "ADS_PDF", "EPRINT_PDF"],
                                "property": ["ADS_OPENACCESS", "REFEREED"],
                            }
                        ]
                    }
                }
            return 200, headers("application/json"), json.dumps(record).encode()

        env = {"SCHOLAR_CONTACT": "mailto:ops@example.edu", "ADS_TOKEN": "ads-secret"}
        listed = work(open_access="https://journal.example.org/a.pdf")
        with mock.patch.dict(os.environ, env), mock.patch.object(ps, "_get", get):
            finder = pf.Finder()
            offered = list(finder.candidates(listed))
        self.assertEqual(
            offered,
            [
                ("listed", "https://journal.example.org/a.pdf"),
                ("unpaywall", "https://repo.example.edu/a.pdf"),
                ("unpaywall", "https://repo.example.edu/a"),
                ("semanticscholar", "https://arxiv.org/pdf/2101.01234"),
                ("semanticscholar", "https://repo.example.org/s2.pdf"),
                # The publisher's PDF is not marked open, so it is not offered.
                (
                    "ads",
                    "https://ui.adsabs.harvard.edu/link_gateway/2024JEx....1....1C/ADS_PDF",
                ),
            ],
        )
        with mock.patch.object(ps, "_get", get):
            # A copy that is not marked open is not offered. The preprint still is.
            closed = work(ids={"doi": "10.1234/closed"})
            self.assertEqual(
                [
                    url
                    for via, url in finder.candidates(closed)
                    if via == "semanticscholar"
                ],
                ["https://arxiv.org/pdf/2101.01234"],
            )
        (unpaywall, plain), (scholar, bare), (ads, signed) = seen[:3]
        self.assertNotIn("Authorization", bare)
        self.assertNotIn("example.edu", scholar)
        self.assertIn("email=ops%40example.edu", unpaywall)
        self.assertNotIn("Authorization", plain)
        self.assertNotIn("ads-secret", unpaywall)
        self.assertEqual(signed["Authorization"], "Bearer ads-secret")
        self.assertNotIn("example.edu", ads)

    def test_a_service_without_a_contact_or_token_is_not_asked_and_a_refusal_closes_it(
        self,
    ):
        calls = []

        def get(url, *rest):
            calls.append(url)
            return 429, headers("text/plain"), b""

        with mock.patch.dict(os.environ, {"SCHOLAR_CONTACT": "", "ADS_TOKEN": ""}):
            finder = pf.Finder()
        with mock.patch.object(ps, "_get", get):
            # The one service that needs no account is asked. Its refusal closes it.
            self.assertEqual(list(finder.candidates(work())), [])
            self.assertEqual((len(calls), finder.closed), (1, {"semanticscholar"}))
            self.assertIn("api.semanticscholar.org", calls[0])
            self.assertEqual(
                list(finder.candidates(work(ids={"arxiv": "2101.01234"}))),
                [("arxiv", "https://arxiv.org/pdf/2101.01234")],
            )
            finder.email = "ops@example.edu"
            self.assertEqual(list(finder.candidates(work())), [])
            self.assertEqual(list(finder.candidates(work(2))), [])
        self.assertEqual(len(calls), 2)
        self.assertEqual(finder.services(), ["arxiv", "listed"])

    def test_a_landing_page_that_names_its_pdf_is_followed_once(self):
        page = b'<html><head><meta content="/a.pdf?x=1&amp;y=2" name="citation_pdf_url"></head>'
        pages = {
            "https://journal.example.org/a": (page, "text/html"),
            "https://journal.example.org/a.pdf?x=1&y=2": (
                b"%PDF-1.7 body",
                "application/pdf",
            ),
            "https://journal.example.org/loop": (
                b'<meta name="citation_pdf_url" content="/a">',
                "text/html",
            ),
        }
        asked = []

        def fetch(url, **limits):
            asked.append((url, limits["limit"]))
            return pages[url]

        with mock.patch.object(ps, "fetch", fetch):
            self.assertEqual(
                pf.download("https://journal.example.org/a"), b"%PDF-1.7 body"
            )
            self.assertEqual(asked[0][1], pf.MAX_PDF)
            with self.assertRaisesRegex(ps.SourceError, "does not serve a PDF"):
                pf.download("https://journal.example.org/loop")

    @unittest.skipUnless(pymupdf, "requires fridica-scholar[pdf]")
    def test_a_pdf_of_another_paper_is_tried_and_passed_over(self):
        copies = {
            "https://example.org/wrong.pdf": PDF,
            "https://example.org/right.pdf": PDF,
        }

        class Two:
            def candidates(self, listed):
                yield "listed", "https://example.org/gone.pdf"
                yield "listed", "https://example.org/right.pdf"

        def download(url):
            if url not in copies:
                raise ps.SourceError("The site answered HTTP 404")
            return copies[url]

        with mock.patch.object(pf, "download", download):
            found, tried = pf.locate(Two(), work())
            self.assertEqual(
                (found["url"], found["data"]), ("https://example.org/right.pdf", PDF)
            )
            self.assertEqual(tried[0]["result"], "The site answered HTTP 404")
            found, tried = pf.locate(Two(), work(title="Deep winds on Saturn"))
            self.assertIsNone(found)
            self.assertEqual(
                tried[1]["result"], "The PDF does not show this title or identifier"
            )


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        located = mock.patch.object(
            pf,
            "locate",
            lambda finder, listed: (
                next(
                    (
                        {"via": via, "url": url, "data": PDF}
                        for via, url in finder.candidates(listed)
                    ),
                    None,
                ),
                [],
            ),
        )
        located.start()
        self.addCleanup(located.stop)

    def record(self):
        return json.loads((self.folder / f"{AUTHOR}.json").read_text())

    def run_fetch(self, db, finder, **options):
        return pf.fetch_missing(
            db, AUTHOR, self.folder, finder=finder, today=TODAY, **options
        )

    def test_conference_abstracts_are_left_alone_unless_asked_for(self):
        works = [
            {**work(1), "type": "conference-abstract"},
            work(2, ids={"doi": "10.5194/egusphere-egu23-4314"}),
            work(3, ids={"doi": "10.5194/EPSC2024-154"}),
            # A Copernicus preprint or journal article is not a meeting abstract.
            work(4, ids={"doi": "10.5194/egusphere-2024-1234"}),
        ]
        db, finder = Db(works), Found()
        result = self.run_fetch(db, finder, limit=1)
        self.assertEqual((result["missing"], result["examined"]), (4, 1))
        self.assertEqual(result["recorded"], {"abstract": 3, "not_found": 1})
        record = json.loads((self.folder / f"{AUTHOR}.json").read_text())
        self.assertEqual(
            record["works"][0]["reason"], "A conference abstract. Not looked for"
        )
        self.assertNotIn("checked", record["works"][0])
        again = self.run_fetch(Db(works), Found(), abstracts=True, again=True)
        self.assertEqual(again["recorded"], {"not_found": 4})

    def test_without_a_parser_the_file_lists_what_was_found_and_what_was_not(self):
        works = [
            work(1),
            work(2),
            work(3, ids={"bibcode": "2024JEx....1....3C"}),
            work(4),
            {**work(5), "state": "review"},
        ]
        db, finder = Db(works), Found(1)
        result = self.run_fetch(db, finder, limit=3)
        self.assertEqual(
            (result["missing"], result["examined"], result["indexed"]), (4, 3, [])
        )
        self.assertEqual(
            result["recorded"],
            {"found": 1, "not_found": 1, "no_identifier": 1, "not_checked": 1},
        )
        self.assertEqual((db.papers, db.linked), ([], []))
        saved = self.record()
        self.assertEqual(saved["format"], "scholar.missing/1")
        self.assertEqual(
            saved["author"], {"id": AUTHOR, "name": "Mira Chen", "orcid": None}
        )
        first, second, third, fourth = saved["works"]
        self.assertEqual(
            (first["key"], first["status"], first["found"], first["checked"]),
            (
                "doi:10.1234/clouds.1",
                "found",
                {"via": "test", "url": "https://example.org/paper.pdf"},
                "2026-12-30",
            ),
        )
        self.assertEqual(
            (second["status"], second["title"]), ("not_found", work()["title"])
        )
        self.assertEqual(third["status"], "no_identifier")
        self.assertEqual(fourth, {**fourth, "status": "not_checked"})
        self.assertNotIn("checked", fourth)
        self.assertEqual(os.stat(self.folder / f"{AUTHOR}.json").st_mode & 0o077, 0)

    def test_a_work_looked_for_lately_is_not_looked_for_again_unless_asked(self):
        db = Db([work(1), work(2)])
        self.run_fetch(db, Found())
        later = Found(2)
        result = pf.fetch_missing(
            db, AUTHOR, self.folder, finder=later, today=date(2027, 1, 20)
        )
        self.assertEqual((later.asked, result["examined"]), ([], 0))
        self.assertEqual(self.record()["works"][0]["checked"], "2026-12-30")
        again = Found(2)
        pf.fetch_missing(
            db, AUTHOR, self.folder, finder=again, today=date(2027, 1, 20), again=True
        )
        self.assertEqual(len(again.asked), 2)
        self.assertEqual(
            [w["status"] for w in self.record()["works"]], ["not_found", "found"]
        )
        stale = Found()
        pf.fetch_missing(db, AUTHOR, self.folder, finder=stale, today=date(2027, 3, 1))
        self.assertEqual(len(stale.asked), 2)

    def test_a_search_cut_short_by_a_closed_service_is_repeated(self):
        db, finder = Db([work(1)]), Found()
        finder.closed = {"unpaywall"}
        self.run_fetch(db, finder)
        self.assertEqual(self.record()["works"][0]["incomplete"], ["unpaywall"])
        later = Found()
        self.run_fetch(db, later)
        self.assertEqual(len(later.asked), 1)
        self.assertNotIn("incomplete", self.record()["works"][0])

    def test_a_found_pdf_is_parsed_and_saved_as_the_persons_suggested_work(self):
        db, content = Db([work(1, ids={"arxiv": "2101.01234"}), work(2)]), Content()
        with mock.patch.object(article, "parse_pdf", side_effect=parsed) as parse:
            result = self.run_fetch(
                db, Found(), content=content, library=("open", "profiles")
            )
            self.assertEqual(result["indexed"], [])
            db.works[0]["ids"]["doi"] = "10.1234/clouds.1"
            result = self.run_fetch(
                db, Found(1), content=content, library=("open", "profiles"), again=True
            )
        (indexed,) = result["indexed"]
        self.assertEqual(
            (indexed["paper_id"], indexed["parse_id"], indexed["ready"]),
            (PAPER, "parse-1", False),
        )
        (paper,) = db.papers
        key = paper["external"]["key"]
        self.assertEqual(
            paper,
            {
                "title": "Cloud cover by latitude",
                "doi": "10.1234/clouds.1",
                "year": 2024,
                "journal": "Journal of Examples",
                "arxiv_id": "2101.01234",
                "external": {
                    "manager": "open",
                    "library": "profiles",
                    "key": key,
                    "version": 1,
                },
            },
        )
        self.assertEqual(db.linked, [(AUTHOR, db.works[0]["id"])])
        ((source, sent, digest),) = content.uploads
        self.assertEqual(sent, PDF)
        self.assertEqual(
            source,
            {
                "manager": "open",
                "library": "profiles",
                "key": key,
                "attachment_key": "pdf-" + digest[:16],
                "version": 1,
                "paper_id": PAPER,
                "doi": "10.1234/clouds.1",
            },
        )
        self.assertEqual(
            parse.call_args.kwargs, {"allow_provider": True, "expected_sha256": digest}
        )
        # The indexed work leaves the file. The local copy and parse are removed.
        self.assertEqual(
            [w["key"] for w in self.record()["works"]], ["doi:10.1234/clouds.2"]
        )
        self.assertEqual(list((self.folder / "work").iterdir()), [])

    def test_an_account_saves_to_the_shared_catalogue(self):
        db, account = Db([work(1)]), Account()
        result = self.run_fetch(db, Found(1), content=account)
        (indexed,) = result["indexed"]
        self.assertEqual(
            {k: indexed[k] for k in ("paper_id", "entry_id", "parse_id", "ready")},
            {
                "paper_id": PAPER,
                "entry_id": "entry-1",
                "parse_id": "parse-9",
                "ready": False,
            },
        )
        # The account holds the reference under its own source name.
        (saved,) = account.saved
        key = saved["external"]["key"]
        self.assertEqual(
            saved["external"],
            {"manager": "open-access", "library": "profiles", "key": key, "version": 1},
        )
        ((source, sent, allowed),) = account.offered
        self.assertEqual((sent, allowed), (PDF, True))
        self.assertEqual(
            (source["paper_id"], source["doi"], source["key"]),
            ("entry-1", "10.1234/clouds.1", key),
        )
        # The trusted record has no library item. The authorship is suggested.
        (paper,) = db.papers
        self.assertNotIn("external", paper)
        self.assertEqual(
            (paper["doi"], db.linked), ("10.1234/clouds.1", [(AUTHOR, work(1)["id"])])
        )
        self.assertEqual(self.record()["works"], [])

        # While another client parses the article nothing is recorded for the person.
        db, busy = Db([work(2)]), Account("wait")
        waiting = self.run_fetch(db, Found(2), content=busy, library=("mine", "papers"))
        self.assertEqual((waiting["indexed"], waiting["recorded"]), ([], {"failed": 1}))
        self.assertEqual(busy.saved[0]["external"]["manager"], "mine")
        self.assertEqual((db.papers, db.linked), ([], []))
        with self.assertRaisesRegex(ValueError, "not a Zotero library"):
            self.run_fetch(db, Found(2), content=busy, library=("zotero", "users/1"))

    def test_a_zotero_library_is_refused(self):
        for library in (("zotero", "users/1"), ("open", ""), None):
            with self.assertRaisesRegex(ValueError, "not a Zotero library"):
                self.run_fetch(
                    Db([work()]), Found(1), content=Content(), library=library
                )

    def test_a_failed_save_keeps_the_parse_and_an_incomplete_parse_waits_for_repair(
        self,
    ):
        db, content = (
            Db([work(1)], paper="33333333-3333-4333-8333-333333333333"),
            Content(),
        )
        options = {"content": content, "library": ("open", "profiles")}
        with mock.patch.object(article, "parse_pdf", side_effect=parsed) as parse:
            first = self.run_fetch(db, Found(1), **options)
            self.assertEqual((first["indexed"], first["recorded"]), ([], {"failed": 1}))
            self.assertIn("two papers", self.record()["works"][0]["reason"])
            # The next run uploads the parse it kept.
            db.paper = PAPER
            second = self.run_fetch(db, Found(1), **options)
            self.assertEqual(len(second["indexed"]), 1)
            self.assertEqual(parse.call_count, 1)

        def partial(source, output, **_):
            Path(output).mkdir()
            raise article.ArticleError("Partial article saved for review")

        db = Db([work(2)])
        with mock.patch.object(article, "parse_pdf", side_effect=partial) as parse:
            self.run_fetch(db, Found(2), **options)
            (entry,) = self.record()["works"]
            self.assertEqual(entry["status"], "partial")
            self.assertTrue(Path(entry["bundle"]).is_dir())
            self.run_fetch(db, Found(2), **options)
            self.assertEqual(parse.call_count, 1)
        self.assertEqual(db.papers, [])

    def test_a_parser_that_refuses_all_work_stops_the_run(self):
        db = Db([work(1), work(2)])
        refusal = article.ProviderUnavailable("The usage limit was reached")
        finder = Found(1, 2)
        with mock.patch.object(article, "parse_pdf", side_effect=refusal) as parse:
            result = self.run_fetch(
                db, finder, content=Content(), library=("open", "profiles")
            )
        self.assertEqual(result["stopped"], "The usage limit was reached")
        self.assertEqual((parse.call_count, len(finder.asked)), (1, 1))
        self.assertEqual(result["recorded"], {"found": 1, "not_checked": 1})

    def test_the_command_lists_open_copies_and_needs_a_library_to_save(self):
        db = Db([work(1)])
        env = {"SCHOLAR_TOKEN": "t" * 32}
        printed = []
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(profile_cli, "Library", lambda **_: db),
            mock.patch.object(pf, "Finder", lambda: Found(1)),
            mock.patch("builtins.print", lambda text: printed.append(json.loads(text))),
        ):
            os.environ.pop("SCHOLAR_FETCH_LIBRARY", None)
            code = profile_cli.main(["fetch", AUTHOR, "--dir", str(self.folder)])
            self.assertEqual((code, printed[0]["recorded"]), (0, {"found": 1}))
            self.assertEqual(printed[0]["file"], str(self.folder / f"{AUTHOR}.json"))
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                profile_cli.main(
                    ["fetch", AUTHOR, "--dir", str(self.folder), "--allow-provider"]
                )


@unittest.skipUnless(
    os.environ.get("SCHOLAR_TEST_DATABASE_URL") and pymupdf,
    "requires PostgreSQL and PDF support",
)
class FetchServiceTests(ServiceFixture):
    def test_a_missing_work_is_fetched_saved_and_found_by_a_search(self):
        tokens = [secrets.token_hex(24) for _ in range(3)]
        grants = [
            {"manager": manager, "library": library, "role": role, "token": token}
            for (manager, library, role), token in zip(
                (
                    ("open", "profiles", "curator"),
                    ("open", "profiles", "reader"),
                    ("zotero", "users/1", "curator"),
                ),
                tokens,
            )
        ]
        with self.server(grants) as url, tempfile.TemporaryDirectory() as folder:
            db, agent = Library(url, self.curator), Library(url, self.agent)
            writer, reader, other = (SemanticLibrary(url, token) for token in tokens)
            orcid = "0000-0002-1825-0097"
            author = db.create_author("Mira Chen", orcid=orcid)["id"]
            page = agent.add_profile_source(
                author, "page", "https://example.edu/~chen/"
            )
            agent.submit_profile_snapshot(
                page["id"],
                text=f"ORCID {orcid}",
                claims=[],
                method="agent",
                extractor="t/1",
            )
            listed = (
                "INSERT INTO scholar_known_works(source_id,scheme,identifier,doi,arxiv,record) "
                f"VALUES ('{uuid.UUID(page['id'])}','doi','10.1234/clouds','10.1234/clouds',NULL,"
                """'{"title":"Cloud cover by latitude","year":2024}'), """
                f"('{uuid.UUID(page['id'])}','arxiv','2101.01234',NULL,'2101.01234',"
                """'{"title":"Cloud cover by latitude: a preprint","year":2021}'), """
                f"('{uuid.UUID(page['id'])}','doi','10.1234/closed','10.1234/closed',NULL,"
                """'{"title":"A paper nobody shares","year":2020}'); """
                "UPDATE scholar_profile_sources SET works_at=now()"
            )
            subprocess.run(
                [
                    "psql",
                    "-w",
                    "-q",
                    "-v",
                    "ON_ERROR_STOP=1",
                    self.database,
                    "-c",
                    listed,
                ],
                check=True,
            )
            self.assertEqual(db.known_works(author)["summary"]["missing"], 3)

            def run(content):
                with (
                    mock.patch.object(pf, "download", lambda url: PDF),
                    mock.patch.object(pf, "shows", lambda listed, text: True),
                    mock.patch.object(article, "parse_pdf", side_effect=parsed),
                ):
                    return pf.fetch_missing(
                        db,
                        author,
                        folder,
                        content=content,
                        library=("open", "profiles"),
                        finder=Found("clouds", "arxiv.2101.01234"),
                        today=TODAY,
                    )

            # A token for another library cannot receive the article. The parse is kept.
            refused = run(other)
            self.assertEqual(
                (refused["indexed"], refused["recorded"]["failed"]), ([], 2)
            )
            self.assertEqual(db.known_works(author)["summary"]["missing"], 1)
            # The records exist now, so the works are no longer missing. They are
            # still tried again, because the file says their save failed.
            result = run(writer)
            self.assertEqual(result["recorded"], {"not_found": 1})
            self.assertEqual((result["missing"], len(result["indexed"])), (3, 2))
            first = pf.fetch_missing(
                db, author, folder, finder=Found(), today=TODAY, again=True
            )
            self.assertEqual(
                (first["missing"], first["recorded"]), (1, {"not_found": 1})
            )
            known = db.known_works(author)
            self.assertEqual(
                {k: known["summary"][k] for k in ("missing", "review")},
                {"missing": 1, "review": 2},
            )
            papers = {w["ids"].get("doi", "arxiv"): w["papers"] for w in known["works"]}
            (paper,) = papers["10.1234/clouds"]
            self.assertEqual(db.paper(paper)["authors"][0]["status"], "suggested")
            # The preprint is indexed by its arXiv DOI.
            (preprint,) = papers["arxiv"]
            self.assertEqual(db.paper(preprint)["doi"], "10.48550/arxiv.2101.01234")
            hits = reader.search("How do clouds vary with latitude in summer?")[
                "results"
            ]
            self.assertEqual({hit["paper_id"] for hit in hits}, {paper, preprint})
            (entry,) = json.loads((Path(folder) / f"{author}.json").read_text())[
                "works"
            ]
            self.assertEqual(
                (entry["key"], entry["status"]), ("doi:10.1234/closed", "not_found")
            )

    def test_an_account_saves_to_the_catalogue_and_another_account_reuses_the_index(
        self,
    ):
        accounts = [
            {
                "id": str(uuid.uuid4()),
                "token": secrets.token_hex(24),
                "agent_token": secrets.token_hex(24),
            }
            for _ in range(2)
        ]
        with (
            self.server(accounts=accounts) as url,
            tempfile.TemporaryDirectory() as folder,
        ):
            db, agent = Library(url, self.curator), Library(url, self.agent)
            first, second = (
                SemanticLibrary(url, a["token"], private=True) for a in accounts
            )
            orcid = "0000-0002-1825-0097"
            author = db.create_author("Mira Chen", orcid=orcid)["id"]
            page = agent.add_profile_source(
                author, "page", "https://example.edu/~chen/"
            )
            agent.submit_profile_snapshot(
                page["id"],
                text=f"ORCID {orcid}",
                claims=[],
                method="agent",
                extractor="t/1",
            )
            listed = (
                "INSERT INTO scholar_known_works(source_id,scheme,identifier,doi,arxiv,record) "
                f"VALUES ('{uuid.UUID(page['id'])}','doi','10.1234/clouds','10.1234/clouds',NULL,"
                """'{"title":"Cloud cover by latitude","year":2024}'), """
                f"('{uuid.UUID(page['id'])}','arxiv','2101.01234',NULL,'2101.01234',"
                """'{"title":"Cloud cover by latitude: a preprint","year":2021}'); """
                "UPDATE scholar_profile_sources SET works_at=now()"
            )
            subprocess.run(
                [
                    "psql",
                    "-w",
                    "-q",
                    "-v",
                    "ON_ERROR_STOP=1",
                    self.database,
                    "-c",
                    listed,
                ],
                check=True,
            )
            with (
                mock.patch.object(pf, "download", lambda url: PDF),
                mock.patch.object(pf, "shows", lambda listed, text: True),
                mock.patch.object(semantic, "parse_pdf", side_effect=parsed) as parse,
            ):
                result = pf.fetch_missing(
                    db,
                    author,
                    folder,
                    content=first,
                    finder=Found("clouds", "arxiv.2101.01234"),
                    today=TODAY,
                )
                self.assertEqual((len(result["indexed"]), result["recorded"]), (2, {}))
                self.assertEqual(parse.call_count, 2)
                known = db.known_works(author)
                self.assertEqual(
                    {k: known["summary"][k] for k in ("missing", "review")},
                    {"missing": 0, "review": 2},
                )
                journal = next(w for w in result["indexed"] if w["ids"].get("doi"))
                self.assertEqual(
                    db.paper(journal["paper_id"])["authors"][0]["status"], "suggested"
                )
                self.assertEqual(
                    first.paper(journal["entry_id"])["doi"], "10.1234/clouds"
                )
                status = first.plan(
                    {
                        "manager": "open-access",
                        "library": "profiles",
                        "key": first.paper(journal["entry_id"])["external_items"][0][
                            "key"
                        ],
                        "attachment_key": "any",
                        "version": 1,
                        "paper_id": journal["entry_id"],
                        "doi": "10.1234/clouds",
                    }
                )
                self.assertEqual(
                    (status["status"], status["parse_id"]),
                    ("embedding", journal["parse_id"]),
                )
                # Another person lists the same paper. Their account reuses the index.
                other = db.create_author("Ravi Shah", orcid="0000-0001-5109-3700")["id"]
                page = agent.add_profile_source(
                    other, "page", "https://example.edu/~shah/"
                )
                agent.submit_profile_snapshot(
                    page["id"],
                    text="ORCID 0000-0001-5109-3700",
                    claims=[],
                    method="agent",
                    extractor="t/1",
                )
                subprocess.run(
                    [
                        "psql", "-w", "-q", "-v", "ON_ERROR_STOP=1", self.database, "-c",
                        (
                            "INSERT INTO scholar_known_works(source_id,scheme,identifier,doi,record) "
                            f"VALUES ('{uuid.UUID(page['id'])}','doi','10.1234/clouds','10.1234/clouds',"
                            """'{"title":"Cloud cover by latitude","year":2024}'); """
                            "UPDATE scholar_profile_sources SET works_at=now()"
                        ),
                    ],
                    check=True,
                )  # fmt: skip
                self.assertEqual(db.known_works(other)["works"][0]["state"], "review")
                self.assertEqual(db.known_works(other)["summary"]["missing"], 0)
                # The paper is already in the catalogue, so a second account that
                # is offered the same file parses nothing.
                again = pf.save(
                    db,
                    second,
                    other,
                    db.known_works(other)["works"][0],
                    PDF,
                    library=pf.CATALOGUE_SOURCE,
                    folder=folder,
                )
                self.assertEqual(parse.call_count, 2)
                self.assertEqual(again["parse_id"], journal["parse_id"])
                self.assertEqual(again["paper_id"], journal["paper_id"])


if __name__ == "__main__":
    unittest.main()
