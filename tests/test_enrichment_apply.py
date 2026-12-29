"""Exercise resumable curation with a local stand-in for the Library client."""

import json
import unittest
from copy import deepcopy
from unittest.mock import Mock

from fridica_scholar.enrichment_apply import apply_plan
from fridica_scholar.library import Library, LibraryError

PERSON = {"name": "Avery Lee", "orcid": "0000-0002-1825-0097", "openalex_id": "A12"}
PROFILE = {**PERSON, "id": "profile"}
LINK = {
    **PERSON,
    "paper_id": "p",
    "entry_id": "b",
    "position": 1,
    "evidence": "Checked deposit",
}
ARTICLE = {
    "doi": "10.1000/p",
    "title": "Clouds",
    "author_orcids": [PERSON["orcid"]],
    "evidence": "Registry",
}
EDGE = {"citing": "p", "cited": "q", "evidence": "Reference 2"}


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock(spec=Library)
        self.db.authors.return_value = []
        self.db.create_author.return_value = PROFILE
        self.db.paper.return_value = {"doi": ARTICLE["doi"], "authors": []}
        self.entry = {
            "id": "b",
            "position": 1,
            "contributor": {"name": "Lee, Avery"},
            "source": "zotero",
            "revision": 0,
        }
        self.db.bylines.return_value = [self.entry]
        self.db.link_byline.side_effect = self.mark_linked
        self.db.catalogue_article.side_effect = LibraryError(404, "not found")
        self.db.citations.return_value = []
        self.plan = deepcopy(
            {
                "inventory": {"p": ARTICLE["doi"], "q": "10.1000/q"},
                "people": [PERSON],
                "links": [LINK],
                "citations": [EDGE],
                "articles": [ARTICLE],
            }
        )

    def mark_linked(self, entry, author, **kwargs):
        self.entry.update(author_id=author, author_orcid=PERSON["orcid"], revision=1)

    def test_existing_author_revoked_since_preview(self):
        self.plan.update(links=[], citations=[], people=[])
        self.db.authors.return_value = [PROFILE]
        self.entry.update(author_id=None, author_orcid=None, revision=2)
        result = apply_plan(self.db, self.plan)
        self.assertEqual(result["conflicts"][0]["reason"], "changed_byline")
        self.db.curate_article.assert_not_called()

    def test_failed_or_withdrawn_citation_blocks_publication(self):
        self.plan.update(links=[], people=[])
        self.plan["articles"][0].update(author_orcids=[], citation_dois=["10.1000/q"])
        self.db.add_citation.side_effect = LibraryError(409, "Conflict")
        first = apply_plan(self.db, self.plan)
        self.assertEqual(first["conflicts"][-1]["reason"], "failed_citation")
        self.plan["citations"] = []
        second = apply_plan(self.db, self.plan)
        self.assertEqual(second["conflicts"][-1]["reason"], "missing_citation")
        self.db.curate_article.assert_not_called()
        self.db.citations.return_value = [EDGE]
        self.assertEqual(apply_plan(self.db, self.plan)["articles"], 1)

    def test_append_preserves_other_references_and_requires_current_review(self):
        doi, ref = ARTICLE["doi"], "10.1000/q"
        edge = dict(EDGE, citing_doi=doi, cited_doi=ref)
        update = {"doi": doi, "expected_revision": 2, "citation_dois": [ref]}
        self.plan.update(
            people=[], links=[], articles=[], citations=[edge], reference_appends=[update]
        )
        self.db.paper.side_effect = lambda pid: {"doi": self.plan["inventory"][pid]}
        self.db.citations.return_value = [edge]
        self.db.catalogue_article.side_effect = None
        self.db.catalogue_article.return_value = {
            "doi": doi, "revision": 3, "title": "Reviewed", "year": 2010,
            "authors": [], "journal": None, "preprint_doi": None,
            "citation_dois": ["10.1000/old"],
        }
        result = apply_plan(self.db, self.plan)
        self.assertEqual(result["conflicts"][0]["reason"], "changed_edition")
        update["expected_revision"] = 3
        self.db.citations.side_effect = [[edge], []]
        result = apply_plan(self.db, self.plan)
        self.assertEqual(result["conflicts"][0]["reason"], "missing_citation")
        self.db.citations.side_effect = None
        update["citation_dois"].append("10.1000/unapproved")
        result = apply_plan(self.db, self.plan)
        self.assertEqual(result["conflicts"][0]["reason"], "unreviewed_reference")
        self.db.curate_article.assert_not_called()
        update["citation_dois"].pop()
        self.assertEqual(apply_plan(self.db, self.plan)["reference_appends"], 1)
        payload = self.db.curate_article.call_args.args[0]
        self.assertEqual(payload["citation_dois"], ["10.1000/old", ref])
        self.assertEqual(payload["title"], "Reviewed")

    def test_new_profile_suggestion_and_directed_citation(self):
        self.db.citations.return_value = [{"citing": "q", "cited": "p"}]
        self.db.paper.side_effect = [
            self.db.paper.return_value,
            {
                "doi": ARTICLE["doi"],
                "authors": [{"id": "profile", "status": "suggested", "revision": 2}],
            },
        ]
        result = apply_plan(self.db, self.plan)
        self.assertEqual(
            result,
            {
                "profiles": 1,
                "confirmations": 1,
                "links": 1,
                "citations": 1,
                "articles": 1,
                "conflicts": [],
            },
        )
        self.db.set_authorship.assert_called_once_with(
            "p", "profile", "confirmed", expected_revision=2, evidence=LINK["evidence"]
        )
        self.db.link_byline.assert_called_once_with(
            "b", "profile", expected_revision=0, evidence=LINK["evidence"]
        )
        self.db.curate_article.assert_called_once_with(
            {**ARTICLE, "expected_revision": 0}
        )

    def test_replay_preserves_existing_records(self):
        self.db.authors.return_value = [PROFILE]
        self.entry.update(author_id="profile", author_orcid=PERSON["orcid"], revision=1)
        self.db.citations.return_value = [{**EDGE, "evidence": "Curator's evidence"}]
        self.db.catalogue_article.side_effect = None
        self.db.catalogue_article.return_value = {"revision": 2}
        self.assertFalse(any(apply_plan(self.db, self.plan).values()))
        for method in (
            "create_author",
            "set_authorship",
            "link_byline",
            "add_citation",
            "curate_article",
        ):
            getattr(self.db, method).assert_not_called()

    def test_resume_after_partial_failure(self):
        self.db.link_byline.side_effect = [
            LibraryError(409, "Private details"),
            self.entry,
        ]
        first = apply_plan(self.db, self.plan)
        self.assertNotIn("Private", json.dumps(first))
        self.assertEqual(first["confirmations"], 1)
        self.assertEqual(first["links"], 0)
        self.assertEqual(first["articles"], 0)
        self.assertEqual(
            [c["section"] for c in first["conflicts"]], ["links", "articles"]
        )
        self.db.authors.return_value = [PROFILE]
        self.db.paper.return_value["authors"] = [
            {"id": "profile", "status": "confirmed", "revision": 4}
        ]
        self.db.citations.return_value = [EDGE]
        self.db.link_byline.side_effect = self.mark_linked
        second = apply_plan(self.db, self.plan)
        self.assertFalse(second["conflicts"])
        self.assertEqual(second["links"], 1)
        self.assertEqual(second["articles"], 1)
        self.db.set_authorship.assert_called_once()
        self.db.create_author.assert_called_once()
        self.db.add_citation.assert_called_once()

    def test_stale_and_conflicting_entries_skip_profile_creation_and_publication(self):
        for field, value in (
            ("id", "another"),
            ("position", 2),
            ("author_id", "someone"),
            ("revision", 1),
            ("contributor", {"name": "A. Lee"}),
            ("contributor", {"name": "Avery Lee", "openalex_id": "A23"}),
        ):
            with self.subTest(field=field):
                self.db.bylines.return_value = [{**self.entry, field: value}]
                self.assertTrue(apply_plan(self.db, self.plan)["conflicts"])
        self.db.bylines.return_value = [
            self.entry,
            {**self.entry, "id": "twin", "position": 2},
        ]
        self.assertTrue(apply_plan(self.db, self.plan)["conflicts"])
        self.db.create_author.assert_not_called()
        self.db.curate_article.assert_not_called()

    def test_existing_decisions_and_openalex_id_are_protected(self):
        self.db.authors.return_value = [PROFILE]
        for status in ("rejected", "unlinked", "withdrawn"):
            self.db.paper.return_value["authors"] = [
                {"id": "profile", "status": status, "revision": 1}
            ]
            self.assertTrue(apply_plan(self.db, self.plan)["conflicts"])
        self.db.paper.return_value["authors"] = []
        for profile in (
            {**PROFILE, "orcid": None},
            {**PROFILE, "openalex_id": "A34"},
            {**PROFILE, "name": "New identity"},
        ):
            self.db.authors.return_value = [profile]
            self.assertTrue(apply_plan(self.db, self.plan)["conflicts"])
        self.db.set_authorship.assert_not_called()
        self.db.link_byline.assert_not_called()
        self.db.curate_article.assert_not_called()
        self.db.update_author.assert_not_called()
        self.db.create_author.assert_not_called()

    def test_changed_doi_blocks_publication_of_original_article(self):
        self.plan["links"][0]["doi"] = ARTICLE["doi"]
        self.db.paper.return_value["doi"] = "10.1000/changed"
        result = apply_plan(self.db, self.plan)
        self.assertEqual(result["conflicts"][0]["reason"], "stale_doi")
        self.db.create_author.assert_not_called()
        self.db.curate_article.assert_not_called()

    def test_never_replace_and_do_not_hide_authentication_failures(self):
        self.plan.update(
            links=[], citations=[], articles=[{**ARTICLE, "expected_revision": 1}]
        )
        self.assertTrue(apply_plan(self.db, self.plan)["conflicts"])
        self.db.curate_article.assert_not_called()
        self.plan["articles"] = [{**ARTICLE, "author_orcids": []}]
        self.db.catalogue_article.side_effect = LibraryError(403, "Denied")
        with self.assertRaises(LibraryError):
            apply_plan(self.db, self.plan)
