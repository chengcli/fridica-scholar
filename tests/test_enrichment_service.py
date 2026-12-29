"""Exercise the reviewed plan through the real API and a disposable database."""

import tempfile
from pathlib import Path
from unittest.mock import patch

from fridica_scholar import Library
from fridica_scholar.enrichment_cli import apply_reviewed, preview

if __package__:
    from .test_enrichment import example
    from .test_service import ServiceFixture
else:
    from test_enrichment import example
    from test_service import ServiceFixture


class EnrichmentServiceTests(ServiceFixture):
    def test_publish_and_repeat(self):
        first, a = example(1)
        second, b = example(2, "A.")
        a["crossref"]["reference"] = [{"DOI": second["doi"]}]
        a["openalex"]["referenced_works"] = [b["openalex"]["id"]]
        records = {first["doi"]: a, second["doi"]: b}
        with self.server() as url, tempfile.TemporaryDirectory() as folder:
            db = Library(url, self.curator)
            root = Path(folder)
            for item in (first, second):
                db.import_paper(
                    {
                        "title": item["title"],
                        "year": item["year"],
                        "doi": item["doi"],
                        "authors": [item["bylines"][0]["contributor"]["name"]],
                        "external": {
                            "manager": "zotero",
                            "library": "users/42",
                            "key": "ABC1234" + item["id"],
                            "version": 1,
                        },
                    }
                )
            with patch(
                "fridica_scholar.enrichment_cli.fetch_sources", return_value=records
            ):
                plan = preview(db, root)
                self.assertEqual(db.inventory()["profiles"], 0)
                result = apply_reviewed(db, root, plan["sha256"])
                self.assertEqual(result["conflicts"], [])
                self.assertEqual(result["profiles"], 1)
                self.assertEqual(result["links"], 2)
                self.assertEqual(result["citations"], 1)
                self.assertEqual(result["articles"], 2)
                self.assertEqual(db.inventory()["confirmed_papers"], 2)
                self.assertFalse(any(apply_reviewed(db, root, plan["sha256"]).values()))
                repeat = preview(db, root)
                for field in ("people", "links", "citations", "articles"):
                    self.assertEqual(repeat[field], 0)

                # Newly corroborated reverse edge on an already curated edition.
                prior = db.catalogue_article(second["doi"])
                b["crossref"]["reference"] = [{"DOI": first["doi"]}]
                b["openalex"]["referenced_works"] = [a["openalex"]["id"]]
                update = preview(db, root)
                self.assertEqual(update["articles"], 0)
                self.assertEqual(update["reference_appends"], 1)
                report = apply_reviewed(db, root, update["sha256"])
                self.assertEqual(report["conflicts"], [])
                self.assertEqual(report["citations"], 1)
                self.assertEqual(report["reference_appends"], 1)
                self.assertEqual(
                    db.catalogue_article(second["doi"]),
                    {**prior, "revision": prior["revision"] + 1, "citation_dois": [first["doi"]]},
                )
                self.assertFalse(any(apply_reviewed(db, root, update["sha256"]).values()))
                self.assertEqual(preview(db, root)["reference_appends"], 0)
