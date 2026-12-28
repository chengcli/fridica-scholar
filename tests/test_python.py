"""Offline tests for an installed fridica-scholar wheel."""

import os
import subprocess
import sys
import unittest
from importlib.metadata import distribution
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import fridica_scholar as scholar


class ScholarTests(unittest.TestCase):
    def setUp(self):
        # Remove real credentials even when a developer has exported them.
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("ALPHAXIV_TOKEN", None)
        os.environ.pop("ADS_TOKEN", None)

    def test_unconfigured_search(self):
        with self.assertRaises(RuntimeError) as error:
            scholar.search("Jupiter")
        self.assertIn("ADS_TOKEN", str(error.exception))
        self.assertIn("ALPHAXIV_TOKEN", str(error.exception))

    def test_provider_operations_require_credentials(self):
        paper = "2023Natur.616..443D"
        for operation, args in [
            (scholar.search, ("Jupiter", "ads")),
            (scholar.resolve, (paper,)),
            (scholar.citations, (paper,)),
            (scholar.references, (paper,)),
            (scholar.export, ([paper],)),
            (scholar.call, ("ads", "search", {"query": "Jupiter"})),
        ]:
            with (
                self.subTest(operation=operation.__name__),
                self.assertRaisesRegex(RuntimeError, "ADS_TOKEN"),
            ):
                operation(*args)
        with self.assertRaisesRegex(RuntimeError, "ALPHAXIV_TOKEN"):
            scholar.call("alphaxiv", "discover_papers", {"question": "Jupiter"})

    def test_bad_arguments(self):
        with self.assertRaisesRegex(RuntimeError, "limit"):
            scholar.search("Jupiter", limit=101)
        with self.assertRaisesRegex(TypeError, "dictionary"):
            scholar.call("ads", "search", ["Jupiter"])

    def test_python_results(self):
        with patch.object(
            scholar._native, "search", return_value='{"papers": [], "warnings": []}'
        ) as search:
            self.assertEqual(scholar.search("Io"), {"papers": [], "warnings": []})
            search.assert_called_once_with("Io", "all", 10)
        with patch.object(scholar._native, "export", return_value='"@article{Io}"'):
            self.assertEqual(scholar.export(["Io"]), "@article{Io}")

    def test_library_rejects_unsafe_connections(self):
        for url in [
            "http://library.invalid",
            "https://user@example.org",
            "https://example.org?token=bad",
            "file:///etc",
        ]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                scholar.Library(url, "secret")
        for token in ["", "two words", "first\nsecond", "a\x00b"]:
            with self.subTest(token=token), self.assertRaises(ValueError):
                scholar.Library("http://127.0.0.1", token)

    def test_byline_candidates_uses_a_validated_entry_uuid(self):
        db = scholar.Library("http://127.0.0.1", "test")
        entry = uuid4()
        with patch.object(db, "_request") as request:
            with self.assertRaises(ValueError):
                db.byline_candidates("bad-id")
            request.assert_not_called()
            self.assertIs(db.byline_candidates(entry.hex), request.return_value)
            request.assert_called_once_with("GET", f"bylines/{entry}/candidates")

    def test_evolution_encodes_filters_without_widening_a_selection(self):
        db = scholar.Library("http://127.0.0.1", "test")
        author, first, second = (str(uuid4()) for _ in range(3))
        path = f"authors/{author}/evolution"
        with patch.object(db, "_request") as request:
            for seeds in ([], iter(()), ["bad-id"]):
                with self.assertRaises(ValueError):
                    db.evolution(author, seed_ids=seeds)
            with self.assertRaises(ValueError):
                db.evolution(author, seed_ids=[first], topic="Winds")
            request.assert_not_called()
            db.inventory()
            request.assert_called_once_with("GET", "inventory")
            db.evolution(author)
            request.assert_called_with("GET", path)
            db.evolution(author, seed_ids=iter([first, second]), year_to=2025, offset=0)
            method, target = request.call_args.args
            self.assertEqual((method, urlsplit(target).path), ("GET", path))
            self.assertEqual(
                parse_qs(urlsplit(target).query),
                {"seed_ids": [f"{first},{second}"], "year_to": ["2025"], "offset": ["0"]},
            )
            topic = "β + τ & clouds? #1"
            db.evolution(author, topic=topic, citation_limit=5, citation_offset=20)
            self.assertEqual(
                parse_qs(urlsplit(request.call_args.args[1]).query),
                {"topic": [topic], "citation_limit": ["5"], "citation_offset": ["20"]},
            )

    def test_cli(self):
        scripts = distribution("fridica-scholar").entry_points
        entry = next(e for e in scripts if e.name == "fridica-scholar")
        self.assertIs(entry.load(), scholar.main)
        self.assertEqual(
            {e.name for e in scripts if e.group == "console_scripts"},
            {"fridica-scholar", "fridica-scholar-mcp"},
        )
        result = subprocess.run(
            [sys.executable, "-m", "fridica_scholar", "--help"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("search", result.stdout)
        self.assertIn("semantic-search", result.stdout)
        self.assertIn("import", result.stdout)

    def test_discovery_and_article_search_have_distinct_commands(self):
        for command, option in (
            ("search", "--provider"),
            ("semantic-search", "--model"),
            ("import", "--allow-provider"),
            ("worker", "--once"),
        ):
            with self.subTest(command=command):
                result = subprocess.run(
                    [sys.executable, "-m", "fridica_scholar", command, "--help"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(option, result.stdout)


if __name__ == "__main__":
    unittest.main()
