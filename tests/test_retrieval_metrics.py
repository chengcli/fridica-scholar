import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from scripts.evaluate_retrieval import load_cases, measure


class RetrievalMetricsTests(unittest.TestCase):
    def test_rank_ten_and_miss(self):
        client = Mock()
        client.search.return_value = {"results": [{"doi": f"10.1000/{n}"} for n in range(1, 12)]}
        result = measure(client, [("one", "10.1000/10"), ("two", "10.1000/11")])
        self.assertEqual(result["ranks"], [10, None])
        self.assertEqual(result["recall_at_10"], 0.5)
        self.assertAlmostEqual(result["ndcg_at_10"], 0.5 / math.log2(11))

    def test_fallback_is_not_scored_as_semantic_success(self):
        client = Mock()
        client.search.return_value = {"results": [], "fallback": "index_unavailable"}
        cases = [("one", "10.1000/1")]
        with self.assertRaises(RuntimeError):
            measure(client, cases, encoder=object())
        client.search.return_value = {"results": [], "reranked": False}
        with self.assertRaises(RuntimeError):
            measure(client, cases, encoder=object(), reranker=object())

    def test_unique_queries_and_bare_dois(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "cases.json"
            row = {"query": " cloud ", "doi": "10.1000/EXAMPLE"}
            path.write_text(json.dumps([row]))
            self.assertEqual(load_cases(path), [("cloud", "10.1000/example")])
            for invalid in ([], [row, row], [dict(row, doi="unknown")]):
                path.write_text(json.dumps(invalid))
                with self.assertRaises(ValueError):
                    load_cases(path)
