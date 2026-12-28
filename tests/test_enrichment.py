"""Offline cross-provider decisions and the review boundary."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fridica_scholar.enrichment import build_plan
from fridica_scholar.enrichment_cli import apply_reviewed, preview
from fridica_scholar.library import Library

ORCID = "0000-0002-1825-0097"


def example(i, given="Avery"):
    doi = f"10.1234/{i}"
    title = f"Example publication {i}"
    entry = {
        "source": "private-manager-key",
        "position": 1,
        "id": f"b{i}",
        "contributor": {"name": given + " Hall"},
        "revision": 0,
    }
    paper = {
        "doi": doi,
        "year": 2000,
        "title": title,
        "id": str(i),
        "authors": [],
        "bylines": [entry],
    }
    serial = {
        "type": "journal",
        "issn_l": "0028-0836",
        "issn": ["0028-0836", "1476-4687"],
        "display_name": "Sample journal",
    }
    pub = {
        "title": [title],
        "DOI": doi,
        "ISSN": ["1476-4687"],
        "published": {"date-parts": [[2000]]},
        "author": [{"given": given, "family": "Hall", "ORCID": ORCID}],
    }
    alex = {
        "doi": "https://doi.org/" + doi,
        "id": f"https://openalex.org/W{i}",
        "title": title,
        "publication_year": 2000,
        "primary_location": {"source": serial},
        "authorships": [
            {
                "author": {
                    "orcid": ORCID,
                    "id": "https://openalex.org/A12",
                    "display_name": given + " Hall",
                }
            }
        ],
    }
    return paper, {"crossref": pub, "openalex": alex, "errors": {}}


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        p, a = example(1)
        q, b = example(2, "A.")
        self.papers = [p, q]
        self.sources = {p["doi"]: a, q["doi"]: b}
        self.a = a
        self.b = b
        a["crossref"]["reference"] = [{"DOI": q["doi"]}, {"DOI": "10.1111/other"}]
        a["openalex"]["referenced_works"] = [b["openalex"]["id"]]

    def plan(self, **kwargs):
        return build_plan(self.papers, self.sources, [], [], **kwargs)

    def test_corroborated_identifiers_are_reused_without_private_labels(self):
        plan = self.plan()
        self.assertEqual(len(plan["people"]), 1)
        self.assertEqual(len(plan["links"]), 2)
        self.assertEqual(plan["links"][1]["profile_name"], "Avery Hall")
        self.assertEqual(plan["articles"][0]["journal"]["issn_l"], "0028-0836")
        self.assertEqual(plan["articles"][0]["citation_dois"], ["10.1234/2"])
        self.assertEqual(plan["articles"][1]["citation_dois"], [])
        self.assertEqual(
            [(c["citing"], c["cited"]) for c in plan["citations"]], [("1", "2")]
        )
        self.assertNotIn("private-manager-key", json.dumps(plan))

    def test_missing_second_source_does_not_create_claims(self):
        self.a["openalex"]["authorships"] = []
        self.a["openalex"]["referenced_works"] = []
        self.a["crossref"]["ISSN"] = ["0028-0835"]
        plan = self.plan()
        self.assertEqual(len(plan["links"]), 1)
        self.assertFalse(plan["citations"])
        self.assertIsNone(plan["articles"][0]["journal"])

    def test_different_openalex_clusters_do_not_replace_orcid(self):
        self.b["openalex"]["authorships"][0]["author"]["id"] = "A99"
        plan = self.plan()
        self.assertEqual(len(plan["people"]), 1)
        self.assertIsNone(plan["people"][0]["openalex_id"])
        self.assertTrue(all(not link["openalex_id"] for link in plan["links"]))

    def test_conflicting_given_names_unassigned(self):
        q, b = example(2, "Adam")
        self.papers[1] = q
        self.sources[q["doi"]] = b
        self.assertFalse(self.plan()["links"])

    def test_edition_conflict_and_existing_publication(self):
        self.a["openalex"]["doi"] = "10.1234/other"
        plan = self.plan(catalogue=[{"doi": "10.1234/2"}])
        self.assertFalse(plan["articles"])
        self.assertFalse(plan["citations"])
        self.assertEqual(plan["held"][0][0], "10.1234/1")

    def test_conflicting_issn_aliases_not_assigned(self):
        serial = self.b["openalex"]["primary_location"]["source"]
        serial["issn_l"] = "1476-4687"
        self.assertTrue(all(a["journal"] is None for a in self.plan()["articles"]))

    @patch("fridica_scholar.enrichment_cli.fetch_sources")
    def test_digest_source_scope_and_stale_inventory(self, fetch):
        db = Mock(spec=Library)
        db.health.return_value = {"library_id": "private"}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaises(ValueError):
                preview(db, root)
            fetch.assert_not_called()
            db.health.return_value = {"status": "ok"}
            db.papers.return_value = self.papers
            db.inventory.return_value = {"with_doi": 2}
            db.citations.return_value = []
            db.catalogue.return_value = []
            db.authors.return_value = []
            db.bylines.side_effect = lambda p: self.papers[int(p) - 1]["bylines"]
            fetch.return_value = self.sources
            report = preview(db, root)
            db.create_author.assert_not_called()
            db.curate_article.assert_not_called()
            self.assertEqual(report["articles"], 2)
            self.assertEqual(Path(report["plan"]).stat().st_mode & 0o077, 0)
            db.papers.return_value = []
            with self.assertRaisesRegex(ValueError, "identities changed"):
                apply_reviewed(db, root, report["sha256"])
            Path(report["plan"]).write_text("{}")
            with self.assertRaisesRegex(ValueError, "changed since review"):
                apply_reviewed(db, root, report["sha256"])
            db.create_author.assert_not_called()
