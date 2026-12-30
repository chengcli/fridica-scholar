"""Offline content client checks using the synthetic article and local smoke encoder."""

import base64
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from fridica_scholar import semantic
from fridica_scholar.library import LibraryError

if __package__:
    from .test_embedding import uncertain_attributes
else:
    from test_embedding import uncertain_attributes

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/p4/example"
SOURCE = {
    "manager": "zotero",
    "library": "users/1",
    "key": "PARENT",
    "attachment_key": "PDF",
    "version": 2,
}
MANIFEST = (EXAMPLE / "out/document.json").read_bytes()
PNG = (EXAMPLE / "out/pages/0001.png").read_bytes()
RECEIPT = json.loads((EXAMPLE / "receipt.json").read_bytes())
PAGE = json.loads(MANIFEST)["pages"][0]


def data(raw):
    return {"data": base64.b64encode(raw).decode("ascii")}


class SemanticClientTests(unittest.TestCase):
    def setUp(self):
        self.client = semantic.SemanticLibrary(token="content")
        self.request = self.client._request = Mock()
        self.id = str(uuid4())

    def test_diverse_evidence_leaves_default_search_and_paper_order_unchanged(self):
        def results(*args):
            return {"results": [{"paper_id": key, "evidence": [1, 2, 3], "pinned": False}
                                for key in ("a", "b")]}

        self.request.side_effect = results
        default = self.client.search("clouds")
        self.assertNotIn("rerank", self.request.call_args.args[2])
        self.assertEqual(default["results"][0]["evidence"], [1, 2])
        site = self.client.search("clouds", diverse_evidence=True)
        self.assertTrue(self.request.call_args.args[2]["rerank"])
        self.assertFalse(site["reranked"])
        self.assertEqual([r["paper_id"] for r in site["results"]], ["a", "b"])
        self.assertEqual(site["results"][0]["evidence"], [1, 2, 3])

    @patch.dict(os.environ, {"SCHOLAR_TOKEN": "ordinary"}, clear=True)
    def test_separate_tokens_and_cli_worker(self):
        for role in (True, False):
            with self.assertRaisesRegex(ValueError, "SCHOLAR_(WORKER|CONTENT)_TOKEN"):
                semantic.SemanticLibrary(worker=role)
        os.environ.update(SCHOLAR_CONTENT_TOKEN="reader", SCHOLAR_WORKER_TOKEN="worker")
        self.assertEqual(semantic.SemanticLibrary()._token, "reader")
        with patch.object(
            semantic.SemanticLibrary, "_request", autospec=True, return_value=None
        ) as call:
            with redirect_stdout(io.StringIO()) as result:
                semantic.main(["worker", "--model", "baseline", "--once"])
            self.assertEqual(call.call_args.args[0]._token, "worker")
            self.assertIsNone(json.loads(result.getvalue()))

    @patch.dict(os.environ, {"SCHOLAR_WORKER_TOKEN": "worker"}, clear=True)
    def test_persistent_worker_reuses_encoder_across_idle_polls(self):
        first, second = {"parse_id": self.id}, {"parse_id": str(uuid4())}
        with (
            patch.object(semantic, "load_encoder") as load,
            patch.object(semantic.time, "sleep") as sleep,
            patch.object(
                semantic.SemanticLibrary,
                "work_once",
                side_effect=[
                    None,
                    dict(first, doi="10.1000/private", paper_id=str(uuid4())),
                    None,
                    second,
                    KeyboardInterrupt(),
                ],
            ) as work,
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(semantic.main(["worker", "--model", "baseline"]), 130)
        load.assert_called_once()
        self.assertEqual([poll.args[0] for poll in work.call_args_list], [load.return_value] * 5)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(
            [json.loads(line) for line in output.getvalue().splitlines()], [first, second]
        )
        load.return_value.close.assert_called_once()

    def test_upload_preserves_manifest_and_png_bytes_only(self):
        with self.assertRaises(ValueError):
            self.client.upload(EXAMPLE, {**SOURCE, "path": "private"})
        self.request.assert_not_called()
        self.request.side_effect = [{"ready": False, "id": self.id}, {}, {}, {"ready": True}]
        self.assertTrue(self.client.upload(EXAMPLE, SOURCE, pdf=EXAMPLE / "input.pdf")["ready"])
        prefix = f"content/uploads/{self.id}"
        self.assertEqual(
            [call.args for call in self.request.call_args_list],
            [
                (
                    "POST",
                    "content/uploads",
                    {
                        "source": SOURCE,
                        "source_sha256": json.loads(MANIFEST)["source_sha256"],
                        "receipt": RECEIPT,
                    },
                ),
                ("PUT", prefix + "/0/0", data(MANIFEST)),
                ("PUT", prefix + "/1/0", data(PNG)),
                ("POST", prefix + "/finish", {}),
            ],
        )
        self.request.reset_mock()
        self.request.side_effect = [{"ready": True, "id": self.id}]
        self.assertTrue(self.client.upload(EXAMPLE, SOURCE)["ready"])
        self.request.assert_called_once()

    def test_worker_verifies_input_before_publishing(self):
        claim = {"lease": self.id, "manifest_sha256": RECEIPT["manifest_sha256"]}
        encoder = semantic.load_encoder("baseline", dimensions=64)
        self.request.side_effect = [claim, data(MANIFEST + b" ")]
        with self.assertRaisesRegex(ValueError, "digest"):
            self.client.work_once(encoder)
        self.request.reset_mock()
        self.request.side_effect = [claim, data(MANIFEST), data(PNG), {}, {"units": 9}]
        self.assertEqual(self.client.work_once(encoder), {"units": 9})
        calls = [call.args for call in self.request.call_args_list]
        prefix = "content/jobs/" + self.id
        self.assertEqual(calls[0], ("POST", "content/claim", {"profile": encoder.profile}))
        self.assertEqual(calls[1:3], [("GET", prefix + "/0"), ("GET", prefix + "/1")])
        self.assertEqual(calls[3][:2], ("PUT", prefix + "/vectors"))
        self.assertEqual(
            [row["unit_id"] for row in calls[3][2]["vectors"]],
            [b["id"] for b in PAGE["blocks"]] + ["style:1", "page:1", "article"],
        )
        self.assertEqual(calls[-1], ("POST", prefix + "/finish", {}))

    def test_batch_limits(self):
        for dimensions in [2, 4096]:
            rows = ((str(i), [0.123456789] * dimensions) for i in range(129))
            batches = list(semantic._batches(rows))
            self.assertEqual(sum(map(len, batches)), 129)
            self.assertTrue(all(len(batch) <= 128 for batch in batches))
            self.assertTrue(
                all(len(json.dumps({"vectors": batch})) <= 1024**2 for batch in batches)
            )

    def test_lexical_fallback_and_no_retry_on_denial(self):
        self.request.return_value = {"results": []}
        result = self.client.search("query", encoder="/missing", style=True, filters={"tag": "A"})
        self.assertTrue(result["fallback"])
        self.request.assert_called_once_with(
            "POST",
            "search/semantic",
            {
                "query": "query",
                "style": True,
                "filters": {"tag": "A"},
                "limit": 10,
            },
        )
        self.request.side_effect = LibraryError(403, "denied")
        with self.assertRaises(LibraryError):
            self.client.search("query", encoder="baseline")
        self.assertEqual(self.request.call_count, 2)

    def test_rerank_includes_context_without_rewriting_the_cited_region(self):
        region = {k: PAGE[k] for k in ("raster", "width_pt", "height_pt")}
        region.update(
            page=1,
            parse_id=self.id,
            excerpt="depend on",
            bbox_pt=[10, 20, 40, 60],
            context={"before": {"excerpt": "Internal waves"}, "after": {"excerpt": "buoyancy."}},
        )
        hit = {"pinned": False, "evidence": [region]}
        self.request.side_effect = [{"results": [hit]}, data(PNG)]
        reranker = Mock()
        reranker.score.return_value = 0.9
        response = self.client.search("waves buoyancy", reranker=reranker)
        self.assertTrue(response["reranked"])
        query, text, image = reranker.score.call_args.args
        self.assertEqual(query, "waves buoyancy")
        self.assertEqual(text, "Internal waves depend on buoyancy.")
        self.assertEqual(image.size, (60, 80))
        self.assertEqual(response["results"][0]["evidence"][0]["excerpt"], "depend on")

        region.update(excerpt="travel through the fluid.", excerpt_tail="Their speeds depend on")
        self.request.side_effect = [{"results": [hit]}, data(PNG)]
        self.client.search("waves buoyancy", reranker=reranker)
        self.assertEqual(
            reranker.score.call_args.args[1],
            "Internal waves travel through the fluid. […] Their speeds depend on buoyancy.",
        )

    def test_rerank_keeps_unreadable_regions_and_sourced_context_separate_from_quotes(self):
        region = {k: PAGE[k] for k in ("raster", "width_pt", "height_pt")}
        region.update(page=1, parse_id=self.id, excerpt="", bbox_pt=[10, 20, 40, 60])
        equation, figure = uncertain_attributes()
        evidence = [
            dict(region, kind="figure", attributes=figure),
            dict(region, kind="equation", attributes=equation),
        ]
        original = json.dumps(evidence)
        hit = {"pinned": False, "evidence": evidence}
        self.request.side_effect = [{"results": [hit]}, data(PNG)]
        reranker = Mock()
        reranker.score.return_value = 0.9
        response = self.client.search("cloudiness", reranker=reranker)
        self.assertTrue(response["reranked"])
        self.assertEqual(json.dumps(response["results"][0]["evidence"]), original)
        fig, eq = [call.args for call in reranker.score.call_args_list]
        self.assertEqual(
            fig[1],
            "Figure\nObserved axis (p1b5) — N\n"
            "Contextual panel_a.variable (p1b3, p1b7) — Cloudiness",
        )
        self.assertEqual(eq[1], "Equation")
        self.assertEqual(fig[2].size, (60, 80))
        self.assertEqual(eq[2].size, (60, 80))

    def test_rerank_preserves_pinned_and_metadata_slots_and_fails_atomically(self):
        region = {k: PAGE[k] for k in ("raster", "width_pt", "height_pt")}
        region.update(page=1, parse_id=self.id, excerpt="caption", bbox_pt=[10, 20, 40, 60])
        results = [
            {"title": "pinned", "pinned": True, "evidence": [region]},
            {"title": "first", "pinned": False, "evidence": [region]},
            {"title": "metadata", "pinned": False, "evidence": []},
            {
                "title": "second",
                "pinned": False,
                "evidence": [region, region, {**region, "excerpt": "equation"}],
            },
        ]
        for scores, reordered in [
            ([0.5, 0.3, 0.4, 0.7], True),
            ([0.5, 0.3, 0.4, float("nan")], False),
        ]:
            self.request.side_effect = [{"results": results.copy()}, data(PNG), data(PNG)]
            reranker = Mock()
            reranker.score.side_effect = scores
            response = self.client.search("query", encoder="baseline", reranker=reranker)
            self.assertEqual(response["reranked"], reordered)
            self.assertEqual(len(reranker.score.call_args_list), 4)
            self.assertEqual(self.request.call_count, 3)
            self.request.reset_mock()
            if reordered:
                self.assertEqual(response["results"][1]["evidence"][0]["excerpt"], "equation")
            self.assertTrue(all(len(hit["evidence"]) <= 2 for hit in response["results"]))
            self.assertEqual(reranker.score.call_args.args[1], "equation")
            self.assertEqual(reranker.score.call_args.args[2].size, (60, 80))
            reranker.close.assert_not_called()
            titles = [paper["title"] for paper in response["results"]]
            self.assertEqual(
                titles,
                ["pinned", "second", "metadata", "first"]
                if reordered
                else ["pinned", "first", "metadata", "second"],
            )
            if not reordered:
                self.assertTrue(all("rerank_score" not in paper for paper in response["results"]))
