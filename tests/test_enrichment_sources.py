"""Offline tests for DOI batches, cross-source isolation and resumable evidence."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fridica_scholar import enrichment_sources as sources


class EnrichmentSourcesTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "evidence"
        self.a, self.b = "10.1234/a", "10.1234/b"
        self.openalex = {
            "doi": f"https://doi.org/{self.a}",
            "id": "https://openalex.org/W1",
        }
        self.crossref = {"DOI": self.b.upper(), "reference": [{"DOI": self.a}]}
        self.ads = {"doi": [self.a], "bibcode": "bib", "reference": ["other"]}
        self.calls = []
        self.replies = []
        for mocked in [
            patch.dict(os.environ, {}, clear=True),
            patch.object(sources, "HTTPSConnection", side_effect=self.connect),
            patch.object(sources.time, "sleep"),
        ]:
            mocked.start()
            self.addCleanup(mocked.stop)

    def connect(self, host, timeout):
        test = self
        self.assertLessEqual(timeout, 30)

        class Connection:
            def request(self, method, path, headers):
                test.assertEqual(method, "GET")
                test.calls.append((host, path, headers))

            def getresponse(self):
                self.status, self.data = test.replies.pop(0)
                return self

            def read(self, size):
                test.assertEqual(self.status, 200)
                return json.dumps(self.data).encode()[:size]

            def close(self):
                pass

        return Connection()

    def fetch(self, *dois, **options):
        return sources.fetch_sources(dois, self.path, **options)

    def test_batch_must_match_exact_doi_and_redownload_only_missing_records(self):
        self.replies = [
            (200, {"results": [{"doi": "10.1234/other"}, self.openalex]}),
            (200, {"message": {"items": [self.crossref]}}),
        ]
        result = self.fetch(self.a, " DOI: 10.1234/A", "https://doi.org/10.1234/B")
        self.assertEqual(len(result), 2)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(result[self.a]["openalex"], self.openalex)
        self.assertIsNone(result[self.a]["crossref"])
        self.assertEqual(result[self.b]["crossref"], self.crossref)
        self.assertEqual(result[self.b]["errors"], {"openalex": "no_match"})
        for key, (_, path, _) in zip(
            ("doi:10.1234/a|10.1234/b", "doi:10.1234/a,doi:10.1234/b"), self.calls
        ):
            self.assertEqual(parse_qs(urlsplit(path).query)["filter"], [key])
        self.replies = [(200, {"doi": self.b}), (200, {"message": {"DOI": self.a}})]
        done = self.fetch(self.a, self.b)
        self.assertEqual(self.fetch(self.a, self.b, offline=True), done)
        self.assertEqual(len(self.calls), 4)
        self.assertTrue(all(not record["errors"] for record in done.values()))
        self.assertEqual(len(list(self.path.iterdir())), 4)

    def test_refresh_removes_withdrawn_evidence_but_retains_cache_on_outage(self):
        self.replies = [(200, self.openalex), (200, {"message": {"DOI": self.a}})]
        self.fetch(self.a)
        self.replies = [(410, None), (503, None)]
        self.fetch(self.a, refresh=True)
        cached = self.fetch(self.a, offline=True)[self.a]
        self.assertIsNone(cached["openalex"])
        self.assertEqual(cached["crossref"], {"DOI": self.a})
        self.replies = [(404, None), (200, {"message": {"DOI": self.b}})]
        self.fetch(self.a, refresh=True)
        self.assertIsNone(self.fetch(self.a, offline=True)[self.a]["crossref"])

    def test_cache_offline_rejects_wrong_work_and_damaged_json(self):
        self.replies = [(200, self.openalex), (200, {"message": {"DOI": self.a}})]
        self.fetch(self.a)
        next(self.path.glob("openalex-*")).write_text("not json")
        next(self.path.glob("crossref-*")).write_text(json.dumps(self.crossref))
        record = self.fetch(self.a, offline=True)[self.a]
        self.assertTrue(
            all(record[key] is None for key in ("ads", "openalex", "crossref"))
        )
        self.assertEqual(
            record["errors"],
            dict.fromkeys(("ads", "crossref", "openalex"), "cache_miss"),
        )
        self.assertEqual(len(self.calls), 2)

    def test_fallback_uses_ads_bearer_and_stops_on_duplicate_dois(self):
        os.environ.update(SCHOLAR_OPENALEX_API_KEY="oa-secret", ADS_TOKEN="ads-secret")
        self.replies = [
            (200, {"results": [self.openalex, self.openalex]}),
            (200, {"message": {"items": [self.crossref]}}),
            (200, {"response": {"docs": [self.ads]}}),
        ]
        record = self.fetch(self.a, self.b)[self.a]
        self.assertIsNone(record["openalex"])
        self.assertEqual(record["errors"]["openalex"], "ambiguous")
        self.assertEqual(record["ads"], self.ads)
        self.assertIn("api_key=oa-secret", self.calls[0][1])
        self.assertNotIn("Authorization", self.calls[0][2])
        self.assertNotIn("Authorization", self.calls[1][2])
        self.assertEqual(self.calls[2][2]["Authorization"], "Bearer ads-secret")
        self.assertNotIn(self.b, parse_qs(urlsplit(self.calls[2][1]).query)["q"][0])
        for file in self.path.iterdir():
            self.assertNotIn("secret", file.read_text())
            self.assertEqual(file.stat().st_mode & 0o077, 0)

    def test_credential_echo_redirect_and_rate_limit_are_not_cached(self):
        os.environ.update(SCHOLAR_OPENALEX_API_KEY="oa-secret", ADS_TOKEN="ads-secret")
        self.replies = [
            (200, {**self.openalex, "bad": "oa-secret"}),
            (302, None),
            (429, None),
        ]
        record = self.fetch(self.a)[self.a]
        self.assertEqual(
            record["errors"],
            {"openalex": "credential_echo", "crossref": "http_302", "ads": "http_429"},
        )
        self.assertEqual(list(self.path.iterdir()), [])
        self.assertNotIn("secret", repr(record))

    def test_ads_all_optional_and_invalid_identifier_stops_before_network(self):
        with self.assertRaises(ValueError):
            self.fetch(self.a, "a local title")
        self.assertFalse(self.calls)
        os.environ["ADS_TOKEN"] = "ads-secret"
        self.replies = [
            (200, self.openalex),
            (200, {"message": {"DOI": self.a}}),
            (200, {"response": {"docs": [self.ads]}}),
        ]
        record = self.fetch(self.a, ads_all=True)[self.a]
        self.assertEqual(record["ads"], self.ads)
        self.assertEqual(self.fetch(self.a, offline=True, ads_all=True)[self.a], record)

    def test_filter_delimiters_force_singletons_and_429_pauses_provider(self):
        special = "10.1234/abc|other"
        self.replies = [
            (429, None),
            (200, {"message": {"DOI": special}}),
            (200, {"message": {"DOI": self.a}}),
        ]
        records = self.fetch(special, self.a)
        self.assertEqual(len(self.calls), 3)
        self.assertIn("abc%7Cother", self.calls[0][1])
        self.assertTrue(
            all(row["errors"]["openalex"] == "http_429" for row in records.values())
        )
        self.assertTrue(all(row["crossref"] for row in records.values()))

    def test_outage_limits_retries_and_preserves_an_independent_source(self):
        ids = [f"10.1234/a<{i}>" for i in range(4)]
        self.replies = [(503, None)] * 3 + [
            (200, {"message": {"DOI": doi}}) for doi in ids
        ]
        records = self.fetch(*ids)
        self.assertEqual(len(self.calls), 7)
        self.assertEqual(records[ids[-1]]["errors"], {"openalex": "unavailable"})
        self.assertTrue(all(row["crossref"] for row in records.values()))

    def test_versioned_arxiv_doi_uses_one_base_identity(self):
        doi = "10.48550/arxiv.1909.11122"
        self.replies = [(200, {"doi": doi}), (404, None)]
        records = self.fetch(doi, doi.upper() + "v2")
        self.assertEqual(list(records), [doi])
        self.assertEqual(records[doi]["openalex"], {"doi": doi})
        self.assertEqual(records[doi]["errors"], {"crossref": "http_404"})
