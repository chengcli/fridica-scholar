"""Verify positive and conflicting ORCID evidence without provider requests."""

import unittest
from copy import deepcopy

from fridica_scholar.enrichment_authors import match_authors, name_key, normalize_orcid

ORCID = "0000-0002-1825-0097"
OTHER = "0000-0002-1694-233X"


def entries(*names, source="zotero"):
    return [
        {
            "id": f"{source}-{position}",
            "position": position,
            "source": source,
            "contributor": {"name": name},
            "author_id": None,
            "revision": 0,
        }
        for position, name in enumerate(names, 1)
    ]


class EnrichmentAuthorTests(unittest.TestCase):
    def setUp(self):
        self.byline = entries("Avery Hall", "François J. Lee")
        self.crossref = {
            "author": [
                {"given": "Avery", "family": "Hall"},
                {
                    "given": "François J.",
                    "family": "Lee",
                    "ORCID": "https://orcid.org/" + ORCID,
                    "authenticated-orcid": True,
                },
            ]
        }
        self.ads = {
            "author": ["Hall, Avery", "Lee, François J"],
            "orcid_pub": ["-", ORCID],
        }
        self.openalex = {
            "authorships": [
                {"author": {"display_name": "Avery Hall"}},
                {
                    "author": {
                        "display_name": "François J. Lee",
                        "id": "https://openalex.org/A123",
                        "orcid": ORCID,
                    }
                },
            ]
        }

    def test_orcid_and_names(self):
        self.assertEqual(normalize_orcid("000000021694233x"), OTHER)
        self.assertEqual(normalize_orcid("http://orcid.org/" + ORCID), ORCID)
        for value in [
            "0000-0002-1825-0098",
            "000000-021694233x",
            "https://example.org/" + ORCID,
            0,
        ]:
            self.assertIsNone(normalize_orcid(value))
        self.assertEqual(name_key("Lee, Franc\u0327ois J."), name_key("François J Lee"))
        self.assertNotEqual(name_key("F. Lee"), name_key("François Lee"))
        self.assertNotEqual(name_key("François Lee"), name_key("Francois Lee"))

    def test_corroborated_position_and_independent_source_copies(self):
        rows = self.byline[::-1] + entries(
            "Hall, Avery", "Lee, François J", source="ris"
        )
        sources = {
            "crossref": self.crossref,
            "ads": self.ads,
            "openalex": self.openalex,
        }
        original = deepcopy((rows, sources))
        matches = match_authors(rows, sources)
        self.assertEqual([x["entry_id"] for x in matches], ["zotero-2", "ris-2"])
        self.assertEqual((rows, sources), original)
        for match in matches:
            self.assertEqual(match["position"], 2)
            self.assertEqual(match["name"], "François J. Lee")
            self.assertEqual(match["orcid"], ORCID)
            self.assertEqual(match["openalex_id"], "A123")
            for label in (
                "Crossref",
                "authenticated",
                "ADS orcid_pub",
                "OpenAlex",
                "2 of 2",
                ORCID,
            ):
                self.assertIn(label, match["evidence"])

    def test_publisher_or_user_deposit_with_exact_byline(self):
        self.crossref["author"][1]["authenticated-orcid"] = False
        for source in (
            {"crossref": self.crossref},
            {"ads": self.ads},
            {"ads": {"author": self.ads["author"], "orcid_user": ["-", ORCID]}},
        ):
            (match,) = match_authors(self.byline, source)
            self.assertEqual(match["orcid"], ORCID)
            self.assertIsNone(match["openalex_id"])
            self.assertNotIn("authenticated", match["evidence"])

    def test_unverified_sources_cannot_confirm(self):
        self.byline[1]["contributor"]["orcid"] = ORCID
        self.ads["orcid_other"] = self.ads.pop("orcid_pub")
        for sources in (
            {},
            {"openalex": self.openalex},
            {"ads": self.ads, "openalex": self.openalex},
        ):
            self.assertEqual(match_authors(self.byline, sources), [])

    def test_invalid_or_disagreeing_identifiers(self):
        for conflicting in (OTHER, "0000-0002-1825-0090", "invalid"):
            with self.subTest(conflicting=conflicting):
                self.ads["orcid_pub"][1] = conflicting
                sources = {"crossref": self.crossref, "ads": self.ads}
                self.assertEqual(match_authors(self.byline, sources), [])
                self.openalex["authorships"][1]["author"]["orcid"] = conflicting
                sources = {"crossref": self.crossref, "openalex": self.openalex}
                self.assertEqual(match_authors(self.byline, sources), [])
        self.crossref["author"][1]["ORCID"] = "0000-0002-1825-0090"
        self.assertEqual(match_authors(self.byline, {"crossref": self.crossref}), [])

    def test_local_claims_veto_assignments_across_sources(self):
        sources = {"crossref": self.crossref, "openalex": self.openalex}
        for field, value in (("orcid", OTHER), ("openalex_id", "A432")):
            copies = entries("Avery Hall", "François J. Lee", source="ris")
            copies[1]["contributor"][field] = value
            self.assertEqual(match_authors(self.byline + copies, sources), [])
        self.byline[0]["contributor"]["orcid"] = ORCID
        self.assertEqual(match_authors(self.byline, sources), [])

    def test_openalex_id_requires_same_orcid_on_exact_position(self):
        sources = {"crossref": self.crossref, "openalex": self.openalex}
        self.openalex["authorships"][1]["author"].pop("orcid")
        self.assertIsNone(match_authors(self.byline, sources)[0]["openalex_id"])
        self.byline[1]["contributor"]["openalex_id"] = "A123"
        self.assertEqual(match_authors(self.byline, sources), [])
        self.openalex["authorships"][1]["author"]["orcid"] = ORCID
        self.openalex["is_authors_truncated"] = True
        self.assertEqual(match_authors(self.byline, sources), [])

    def test_linked_cleared_and_disputed_positions_are_preserved(self):
        for changes in (
            {"author_id": "person", "author_orcid": ORCID, "revision": 1},
            {"author_id": "person"},
            {"revision": 2},
            {"evidence": "Assignment removed by curator"},
        ):
            row = {**self.byline[1], **changes}
            self.assertEqual(
                match_authors([self.byline[0], row], {"crossref": self.crossref}), []
            )

    def test_byline_order_and_length(self):
        sources = {"crossref": self.crossref}
        self.assertEqual(match_authors(self.byline[1:], sources), [])
        self.assertEqual(
            match_authors(entries("François J. Lee", "Avery Hall"), sources), []
        )
        self.assertEqual(match_authors(entries("Avery Hall", "F. J. Lee"), sources), [])
        self.assertEqual(
            match_authors(entries("Avery Hall", "François J. Lee", "I. Kim"), sources),
            [],
        )
        self.ads["orcid_pub"] = [ORCID]
        self.assertEqual(match_authors(self.byline, {"ads": self.ads}), [])

    def test_namesakes_or_reused_ids_prevent_position_assignment(self):
        for first in ("François J Lee", "Lee, F."):
            self.assertEqual(
                match_authors(
                    entries(first, "François J. Lee"), {"crossref": self.crossref}
                ),
                [],
            )
        self.crossref["author"][0]["ORCID"] = ORCID
        self.assertEqual(match_authors(self.byline, {"crossref": self.crossref}), [])
        self.ads["author"][0] = "François J Lee"
        self.assertEqual(match_authors(self.byline, {"ads": self.ads}), [])
