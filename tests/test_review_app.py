"""Exercise the private review workspace with a synthetic paper and no live services."""

import hashlib
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fridica_scholar import (
    article,
    layers,
    regions,
    review,
    review_app,
    review_cases,
    review_retry,
    semantic,
    zotero,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/p4/example"


class ReviewAppTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / zotero.JOBS
        self.job = self.folder / f"scholar-{uuid4()}"
        self.job.mkdir(parents=True)
        source = {
            "manager": "zotero",
            "library": "users/42",
            "key": "PARENT23",
            "attachment_key": "ATTACH23",
            "version": 1,
        }
        (self.job / "source.json").write_text(json.dumps(source))
        pdf = self.job / "input.pdf"
        shutil.copyfile(EXAMPLE / "input.pdf", pdf)
        self.bundle = self.job / "bundle"
        self.doc = article.validate_bundle(EXAMPLE, source=pdf, destination=self.bundle)
        self.flag("visual")

    def flag(self, issue, index=4):
        page = self.doc["pages"][0]
        page.update(state="partial", issues=[issue])
        if index is not None:
            page["blocks"][index]["issues"] = [issue]
        self.save_partial()

    def save_partial(self):
        raw = json.dumps(self.doc).encode()
        (self.bundle / "out/document.json").write_bytes(raw)
        receipt = {
            "status": "partial",
            "errors": ["page"],
            "page_count": 1,
            "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        }
        (self.bundle / "receipt.json").write_text(json.dumps(receipt))

    def load(self, **options):
        self.app = review_app.App(self.folder, semantic._review_job, **options)
        self.app.rebuild()
        (item,) = json.loads(self.app.get("/items")[1])["items"]
        return item

    def decide(self, item, decision, note="", ignore=None):
        data = {"id": item["id"], "version": item["version"], "decision": decision, "note": note}
        if ignore is not None:
            data["ignore"] = ignore
        return self.app.post("/decision", data)["item"]

    def test_review_names_the_provider_that_receives_content(self):
        self.addCleanup(article.select_provider, None)
        for name, label in (("codex", "Codex"), ("claude", "Claude")):
            article.select_provider(name)
            self.load(allow_provider=True)
            data = json.loads(self.app.get("/items")[1])
            self.assertEqual((data["can_retry"], data["provider"]), (True, label))
        article.select_provider(None)
        with (
            patch.dict("os.environ", {"SCHOLAR_PDF_PROVIDER": "gemini"}),
            self.assertRaisesRegex(ValueError, "Unknown PDF provider"),
        ):
            self.load(allow_provider=True)

    def test_local_note_survives_restart_and_rejects_stale_form_or_revision(self):
        item = self.load()
        self.assertEqual(item["group"], "agent")
        self.assertIn("Human review (0)", (self.folder / "review.html").read_text())
        saved = self.decide(item, "replace", "Better scan needed · page 1")
        self.assertEqual(self.load(), saved)
        with self.assertRaises(ValueError):
            self.decide(item, "open")
        with self.assertRaises(ValueError):
            self.decide(saved, "open", "x" * 1001)
        reopened = self.decide(saved, "open", "Found a copy")
        self.assertEqual(self.load()["decision"], "open")
        self.flag("geometry")
        with self.assertRaises(ValueError):
            self.decide(reopened, "retry")
        current = self.load()
        self.assertEqual(current["note"], "")
        self.assertFalse(current["eligible"])
        with self.assertRaises(ValueError):
            self.decide(current, "accept")

    def test_evidence_only_serves_intact_files_referenced_by_the_case(self):
        item = self.load()
        (flag,) = item["flags"]
        self.assertEqual(flag["block"], "p1b5")
        self.assertTrue(all(0 <= value <= 1 for value in flag["box"]))
        for path in ("/source.json", "/pdf/unknown", f"/page/{item['id']}/2"):
            with self.assertRaises(KeyError):
                self.app.get(path)
        for route, mime, path in (
            (item["pdf"], "application/pdf", self.job / "input.pdf"),
            (flag["image"], "image/png", self.bundle / "out/pages/0001.png"),
        ):
            self.assertEqual(self.app.get("/" + route), (mime, path.read_bytes()))
            path.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                self.app.get("/" + route)

    def test_whole_page_geometry_shows_actual_boundaries_without_flagging_every_block(self):
        page = self.doc["pages"][0]
        page["blocks"][4]["issues"] = []
        self.flag("geometry", index=2)
        (specific,) = self.load()["flags"]
        self.assertEqual(specific["block"], "p1b3")
        self.assertTrue(specific["box"])
        self.assertFalse(specific["outlines"])
        page["blocks"][2]["issues"] = []
        self.flag("geometry", index=None)
        (whole,) = self.load()["flags"]
        self.assertIsNone(whole["box"])
        self.assertEqual(whole["block"], "")
        self.assertEqual(len(whole["outlines"]), len(page["blocks"]))
        self.assertEqual(whole["outlines"][2], [round(x, 6) for x in specific["box"]])
        self.assertIn("whole page", whole["guidance"])
        self.assertNotIn("highlighted area", whole["guidance"])

    def test_low_confidence_transcription_and_literal_gaps_have_distinct_guidance(self):
        blocks = self.doc["pages"][0]["blocks"]
        blocks[4]["issues"] = []
        self.flag("unreadable", index=2)
        (uncertain,) = self.load()["flags"]
        self.assertIn("could not verify", uncertain["guidance"])
        blocks[2]["content"]["text"] = "Magnitude of [unreadable] Lyrae."
        self.flag("unreadable", index=2)
        (gap,) = self.load()["flags"]
        self.assertIn("missing or damaged", gap["guidance"])

    def test_older_transcription_gets_one_proofread_and_preserves_card_on_failure(self):
        self.doc["pages"][0]["blocks"][4]["issues"] = []
        self.flag("unreadable", index=2)
        task = self.spent_layout()
        self.assertEqual(task[0].new_passes, ("proofread",))
        with (
            patch.object(zotero, "check_source"),
            patch.object(layers, "_pass", side_effect=self.unresolved) as agent,
        ):
            self.assertIsNone(self.app._recover(*task))
        self.assertEqual([c.args[3] for c in agent.call_args_list], ["proofread-text.md", "audit-pdf.md"])
        self.assertEqual(self.load(allow_provider=True, auto_retry=True)["id"], task[0].key)
        self.assertIsNone(self.app._next())

    def test_provider_requires_opt_in_and_reopening_cancels_a_queued_retry(self):
        with self.assertRaises(ValueError):
            self.load(auto_retry=True)
        saved = self.decide(self.load(), "retry")
        self.assertIsNone(self.app._next())
        self.assertEqual(self.load(allow_provider=True), saved)
        self.assertIsNone(self.app._next())
        queued = self.decide(saved, "retry")
        with self.assertRaises(ValueError):
            self.decide(queued, "retry")
        self.decide(queued, "open")
        self.assertIsNone(self.app._next())

    def test_zotero_outage_does_not_spend_recovery_and_open_notes_do_not_block_it(self):
        item = self.load(allow_provider=True, auto_retry=True)
        held = self.decide(item, "replace")
        self.assertIsNone(self.app._next())
        self.decide(held, "open", "Read the caption")
        with patch.object(zotero, "check_source", side_effect=ValueError("offline")):
            self.assertIsNone(self.app._recover(*self.app._next()))
        self.assertFalse(list(self.folder.glob("review-attempt-*.json")))
        self.assertIsNone(self.app._next())
        with (
            patch("time.monotonic", return_value=float("inf")),
            patch.object(zotero, "check_source"),
            patch.object(review_app.review_retry, "run") as run,
        ):
            self.app._recover(*self.app._next())
        run.assert_called_once()
        self.assertNotIn("Read the caption", str(run.call_args))
        self.assertIsNone(self.app._next())

    def test_one_corrupt_decision_cannot_hide_other_papers(self):
        item = self.load()
        path = self.folder / f"review-decision-{item['id']}.json"
        path.write_text("invalid")
        scan = self.folder / "pdf-scan-users-42-PARENT24.json"
        scan.write_text(
            json.dumps(
                {
                    "format": "scholar.pdf-scan/1",
                    "library": "users/42",
                    "key": "PARENT24",
                    "title": "Another paper",
                    "warnings": [{"kind": "mismatch"}],
                }
            )
        )
        self.app.rebuild()
        items = json.loads(self.app.get("/items")[1])["items"]
        self.assertEqual(len(items), 2)
        affected = next(i for i in items if i["id"] == item["id"])
        self.assertTrue(affected["readonly"])
        other = next(i for i in items if i["id"] != item["id"])
        self.assertEqual(self.decide(other, "confirmed")["group"], "agent")
        self.assertEqual(path.read_text(), "invalid")

    def test_only_a_completed_unsuccessful_recovery_reaches_human_review(self):
        self.load(allow_provider=True, auto_retry=True)
        task = self.app._next()
        self.assertIsNone(self.app._next())
        audit = {
            "source_sha256": self.doc["source_sha256"],
            "checked_pages": [1],
            "checked_repairs": [],
            "verdict": "review",
            "findings": [{"page": 1, "block_id": "p1b5", "issue": "visual"}],
        }
        replies = [{"repairs": []}] * 3 + [{"assessments": []}, audit]
        with (
            patch.object(zotero, "check_source"),
            patch.object(layers, "_pass", side_effect=replies),
        ):
            fresh = self.app._recover(*task)
        escalated = self.load(allow_provider=True, auto_retry=True)
        self.assertEqual(escalated["group"], "human")
        self.assertIn("Human review (1)", (self.folder / "review.html").read_text())
        saved = self.decide(escalated, "retry")
        self.assertEqual(self.load()["group"], "agent")
        self.assertIn("Human review (0)", (self.folder / "review.html").read_text())
        self.decide(saved, "open")
        (fresh / "review-exhaustion.json").unlink()
        self.assertEqual(self.load(allow_provider=True, auto_retry=True)["group"], "agent")
        # An attempt that ended without a result gets one more. Then a person decides.
        again = self.app._next()
        self.assertTrue(again[3])
        with (
            patch.object(zotero, "check_source"),
            patch.object(review_app.review_retry, "run", side_effect=ValueError("no result")),
            self.assertRaises(ValueError),
        ):
            self.app._recover(*again)
        stuck = self.load(allow_provider=True, auto_retry=True)
        self.assertEqual(
            (stuck["group"], stuck["reason"]),
            ("human", "Automatic recovery did not finish. Check the source below."),
        )
        self.assertTrue(stuck["ignorable"])
        self.assertIsNone(self.app._next())
        self.assertIn("Human review (1)", (self.folder / "review.html").read_text())

    def spent_layout(self):
        item = self.load()
        path = review_app._attempt(self.folder, self.app.cases[item["id"]])
        path.write_text(json.dumps({"tries": 2, "margin": True, "prose": True, "cover": True}))
        self.assertEqual(self.load()["group"], "human")
        self.assertIsNone(self.app._next())
        self.assertEqual(self.load(allow_provider=True, auto_retry=True)["group"], "agent")
        return self.app._next()

    def test_layout_recheck_verifies_without_transcribing_again(self):
        task = self.spent_layout()
        report = {
            "source_sha256": self.doc["source_sha256"],
            "checked_pages": [1],
            "checked_repairs": [],
            "verdict": "pass",
            "findings": [],
            "cleared": [{
                "page": 1, "block_id": "p1b5", "issue": "visual",
                "reason": "Caption and three band values agree with the image.",
            }],
        }
        with (
            patch.object(zotero, "check_source"),
            patch.object(layers, "_pass", return_value=report) as agent,
        ):
            fresh = self.app._recover(*task)
        self.assertEqual([call.args[3] for call in agent.call_args_list], ["audit-pdf.md"])
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        self.assertEqual(doc["pages"][0]["blocks"][4]["content"],
                         self.doc["pages"][0]["blocks"][4]["content"])
        self.assertNotIn(review_retry.ACCEPTED, doc["producer"]["tools"])
        self.assertIn(layers._VERIFIED, doc["producer"]["tools"])
        self.assertTrue(self.load()["readonly"])
        self.assertIn("Human review (0)", (self.folder / "review.html").read_text())

    def test_old_contour_flag_gets_one_assessment_before_audit(self):
        self.doc["pages"][0]["blocks"][4]["content"]["caption"] = "Contour lines at 10 K."
        self.flag("visual")
        item = self.load()
        path = review_app._attempt(self.folder, self.app.cases[item["id"]])
        path.write_text(json.dumps({"tries": 2, "layout": True}))
        self.load(allow_provider=True, auto_retry=True)
        task = self.app._next()
        assessment = {"assessments": [{"block_id": "p1b5", "attributes": [{
            "name": "label.1", "status": "unknown", "value": None,
            "sources": ["p1b5"], "reason": "Crowded contour label."
        }]}]}
        audit = {
            "source_sha256": self.doc["source_sha256"], "checked_pages": [1],
            "checked_repairs": ["p1b5"], "verdict": "pass", "findings": [], "cleared": [],
        }
        with (
            patch.object(zotero, "check_source"),
            patch.object(layers, "_pass", side_effect=[assessment, audit]) as agent,
        ):
            fresh = self.app._recover(*task)
        self.assertEqual([c.args[3] for c in agent.call_args_list], ["understand.md", "audit-pdf.md"])
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        block = doc["pages"][0]["blocks"][4]
        self.assertEqual(block["attributes"][0]["status"], "unknown")
        self.assertEqual(block["content"]["labels"],
                         self.doc["pages"][0]["blocks"][4]["content"]["labels"][1:])
        self.assertTrue(json.loads(path.read_text())["grid_or_contour"])

    def test_table_recheck_retains_row_locations_and_distinguishes_blank_cells(self):
        blocks = self.doc["pages"][0]["blocks"]
        blocks[4]["issues"] = []
        cells = blocks[5]["content"]["cells"]
        cells[10]["text"] = ""
        self.flag("table", index=5)
        task = self.spent_layout()
        self.assertEqual(task[0].new_passes, ("grid_or_contour",))
        self.assertIn("Row 4 · C1 South · C2 [blank] · C3 0.45", task[0].item["flags"][0]["excerpt"])
        cells[10]["text"] = None
        self.assertFalse(review_retry.can_recheck(self.doc))
        self.assertIn("C2 [unreadable]", review_cases._excerpt(blocks[5]["content"]))

    def test_failed_layout_recheck_keeps_original_review_once(self):
        task = self.spent_layout()
        before = self.jobs()
        with (
            patch.object(zotero, "check_source"),
            patch.object(layers, "_pass", side_effect=self.unresolved),
        ):
            self.assertIsNone(self.app._recover(*task))
        self.assertEqual(self.jobs(), before)
        item = self.load(allow_provider=True, auto_retry=True)
        self.assertEqual(item["id"], task[0].key)
        self.assertEqual(item["group"], "human")
        self.assertIsNone(self.app._next())

    def test_passing_prose_audit_clears_human_review_without_approval(self):
        blocks = self.doc["pages"][0]["blocks"]
        blocks[4]["issues"] = []
        blocks[2]["content"]["text"] = "The exper[unreadable] was repeated in winter."
        self.flag("unreadable", index=2)
        item = self.load()
        case = self.app.cases[item["id"]]
        review_app._attempt(self.folder, case).write_text(json.dumps({"tries": 2}))
        self.assertEqual(self.load()["group"], "human")
        self.load(allow_provider=True, auto_retry=True)
        fill = {"text": "iment", "reason": "Repeated noun in the preceding sentence."}
        replies = [{"repairs": []}] * 3 + [
            {"repairs": [{"block_id": "p1b3", "fills": [fill]}]},
            {
                "source_sha256": self.doc["source_sha256"],
                "checked_pages": [1],
                "checked_repairs": ["p1b3"],
                "verdict": "pass",
                "findings": [],
            },
        ]
        with (
            patch.object(zotero, "check_source"),
            patch.object(layers, "_pass", side_effect=replies),
        ):
            fresh = self.app._recover(*self.app._next())
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        self.assertEqual(doc["pages"][0]["blocks"][2]["attributes"][0]["status"], "inferred")
        self.assertNotIn(review_retry.ACCEPTED, doc["producer"]["tools"])
        repaired = self.load(allow_provider=True, auto_retry=True)
        self.assertEqual(repaired["group"], "accepted")
        self.assertTrue(repaired["readonly"])
        self.assertIsNone(self.app._next())
        self.assertIn("Human review (0)", (self.folder / "review.html").read_text())

    def test_publisher_check_reopens_only_eligible_spent_papers_once(self):
        blocks = self.doc["pages"][0]["blocks"]
        blocks[4]["issues"] = []
        self.flag("visual", index=0)
        item = self.load()
        case = self.app.cases[item["id"]]
        path = review_app._attempt(self.folder, case)
        path.write_text(json.dumps({"tries": 2, "prose": True}))
        self.assertEqual(self.load(allow_provider=True, auto_retry=True)["group"], "agent")
        task = self.app._next()
        self.assertEqual(task[0].new_passes, ("margin",))
        with (
            patch.object(zotero, "check_source"),
            patch.object(layers, "_pass", side_effect=self.unresolved),
        ):
            self.app._recover(*task)
        self.assertTrue(json.loads(path.read_bytes())["margin"])
        self.assertEqual(self.load(allow_provider=True, auto_retry=True)["group"], "human")
        self.assertIsNone(self.app._next())

    def journal_banner(self):
        blocks = self.doc["pages"][0]["blocks"]
        blocks[4]["issues"] = []
        header = blocks.pop(0)
        for index, (box, text, issues) in enumerate([
            ([25, 8, 75, 45], "EXAMPLE", ["visual"]),
            ([200, 14, 300, 25], "Clouds", []),
            ([110, 34, 390, 44], "journal homepage: www.example.com/locate/clouds", []),
            ([410, 6, 465, 45], "CLOUDS\nJournal of Weather\n[unreadable]", ["unreadable"]),
        ]):
            content = dict(header["content"], text=text)
            blocks.insert(index, dict(header, bbox_pt=box, content=content, issues=issues))
        for n, block in enumerate(blocks, 1):
            block["id"] = f"p1b{n}"
        self.doc["pages"][0]["issues"] = ["visual", "unreadable"]
        self.save_partial()
        return blocks

    def test_journal_banner_requires_separate_matching_header_panels(self):
        logo, journal, link, cover, title, *_ = self.journal_banner()

        def proposals():
            return set(regions.masthead(self.doc, regions.targets(self.doc)))

        self.assertEqual(proposals(), {"p1b1", "p1b4"})
        with patch.dict(title["content"], role="heading"):
            self.assertFalse(proposals())
        with patch.dict(link["content"], text="See our research website"):
            self.assertFalse(proposals())
        with patch.dict(logo["content"], role="author"):
            self.assertEqual(proposals(), {"p1b4"})
        with patch.dict(logo["content"], text="Unrelated"):
            self.assertEqual(proposals(), {"p1b4"})
        with patch.dict(journal["content"], text="Other journal"):
            self.assertEqual(proposals(), {"p1b1"})
        with patch.dict(cover["content"], text="CLOUDS\nDOI 10.1234/paper"):
            self.assertEqual(proposals(), {"p1b1"})
        with patch.dict(cover, bbox_pt=[410, 6, 465, 60]):
            self.assertEqual(proposals(), {"p1b1"})
        with patch.dict(title, attributes=[{"sources": ["p1b4"]}]):
            self.assertEqual(proposals(), {"p1b1"})

    def test_spent_banner_goes_directly_to_audit_and_preserves_article(self):
        self.journal_banner()
        task = self.spent_layout()
        self.assertEqual(task[0].new_passes, ("masthead",))
        audit = {
            "source_sha256": self.doc["source_sha256"], "checked_pages": [1],
            "checked_repairs": ["p1b1", "p1b4"], "verdict": "pass", "findings": [],
        }
        with (
            patch.object(zotero, "check_source"),
            patch.object(layers, "_pass", return_value=audit) as agent,
        ):
            fresh = self.app._recover(*task)
        agent.assert_called_once()
        self.assertEqual(agent.call_args.args[3], "audit-pdf.md")
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        self.assertIn(regions.OMITTED, doc["producer"]["tools"])
        original = self.doc["pages"][0]
        self.assertEqual(doc["pages"][0]["raster"], original["raster"])
        self.assertEqual(
            [b["content"] for b in doc["pages"][0]["blocks"]],
            [b["content"] for b in original["blocks"] if b["id"] not in audit["checked_repairs"]],
        )
        self.assertTrue(self.load()["readonly"])

    def test_disputed_banner_keeps_both_panels_without_repeated_retries(self):
        self.journal_banner()
        task = self.spent_layout()
        audit = {
            "source_sha256": self.doc["source_sha256"], "checked_pages": [1],
            "checked_repairs": ["p1b1", "p1b4"], "verdict": "review",
            "findings": [{"page": 1, "block_id": "p1b4", "issue": "unreadable"}],
        }
        with (
            patch.object(zotero, "check_source"),
            patch.object(layers, "_pass", return_value=audit),
        ):
            self.assertIsNone(self.app._recover(*task))
        item = self.load(allow_provider=True, auto_retry=True)
        self.assertEqual(item["id"], task[0].key)
        self.assertEqual([f["block"] for f in item["flags"]], ["p1b1", "p1b4"])
        self.assertIsNone(self.app._next())

    def test_dense_cover_gets_one_retry_after_the_old_margin_pass(self):
        blocks = self.doc["pages"][0]["blocks"]
        blocks[4]["issues"] = []
        blocks[0]["bbox_pt"] = [410, 6, 448, 50]
        blocks[0]["content"]["text"] = "Editorial board\n" * 24
        self.flag("visual", index=0)
        item = self.load()
        path = review_app._attempt(self.folder, self.app.cases[item["id"]])
        path.write_text(json.dumps({"tries": 2, "prose": True, "margin": True}))
        self.assertEqual(self.load(allow_provider=True, auto_retry=True)["group"], "agent")
        task = self.app._next()
        self.assertEqual(task[0].new_passes, ("cover",))
        with (
            patch.object(zotero, "check_source"),
            patch.object(layers, "_pass", side_effect=self.unresolved),
        ):
            self.app._recover(*task)
        self.assertTrue(json.loads(path.read_bytes())["cover"])
        self.assertEqual(self.load(allow_provider=True, auto_retry=True)["group"], "human")
        self.assertIsNone(self.app._next())

    def test_previous_attempt_limit_opens_once_for_new_prose_pass(self):
        block = self.doc["pages"][0]["blocks"][2]
        block["content"]["text"] = "The exper[unreadable] was repeated in winter."
        block["issues"] = ["unreadable"]
        self.flag("unreadable")
        item = self.load()
        case = self.app.cases[item["id"]]
        path = review_app._attempt(self.folder, case)
        old = {"id": case.key, "manifest": case.manifest, "tries": 2}
        path.write_text(json.dumps(old))
        self.assertEqual(self.load()["group"], "human")
        self.assertIsNone(self.app._next())
        for outage in (True, False):
            self.assertEqual(self.load(allow_provider=True, auto_retry=True)["group"], "agent")
            task = self.app._next()
            self.assertEqual(task[0].key, case.key)
            failure = article.ProviderUnavailable("offline") if outage else ValueError("invalid")
            with (
                patch.object(zotero, "check_source"),
                patch.object(review_retry, "run", side_effect=failure),
                self.assertRaises(type(failure)),
            ):
                self.app._recover(*task)
            if outage:
                self.assertEqual(json.loads(path.read_bytes()), old)
        self.assertEqual(self.load(allow_provider=True, auto_retry=True)["group"], "human")
        self.assertIsNone(self.app._next())

    def test_provider_outage_pauses_recovery_without_spending_the_attempt(self):
        outage = article.ProviderUnavailable("Claude is unavailable: You've hit your limit")
        self.load(allow_provider=True, auto_retry=True)
        task = self.app._next()
        for used in (0, 1):
            record = review_app._attempt(self.folder, task[0])
            if used:
                # A record from before attempts were counted stands for one of them.
                record.write_text(json.dumps({"id": task[0].key, "manifest": task[0].manifest}))
            with (
                self.subTest(used=used),
                patch.object(zotero, "check_source"),
                patch.object(article, "_execute", side_effect=outage) as provider,
                self.assertRaises(article.ProviderUnavailable),
            ):
                self.app._recover(*task)
            provider.assert_called_once()
            self.assertEqual(review_app.review_retry.tries(record), used)
            # No copy of the unchanged partial is published.
            self.assertEqual([p.name for p in self.folder.glob("scholar-*")], [self.job.name])
            self.assertFalse(list(self.folder.glob(".review-*")))
        with redirect_stderr(io.StringIO()) as log:
            self.app._pause(str(outage), task)
        self.assertIn("hit your limit", log.getvalue())
        self.assertEqual(json.loads(self.app.get("/items")[1])["outage"], str(outage))
        self.assertIsNone(self.app._next())
        later = time.monotonic() + review_app._PAUSE + 1
        with patch("time.monotonic", return_value=later):
            self.assertIsNone(json.loads(self.app.get("/items")[1])["outage"])
            self.assertEqual(self.app._next()[0].key, task[0].key)
        with (
            patch.object(zotero, "check_source"),
            patch.object(review_app.review_retry, "run", return_value=None),
        ):
            self.app._recover(*task)
        self.assertEqual(review_app.review_retry.tries(record), 2)
        self.assertEqual((self.app.outage, self.app.backoff), (None, review_app._PAUSE))

    def test_outage_keeps_a_requested_retry_queued_and_acceptance_working(self):
        item = self.escalate()
        self.load(allow_provider=True)
        self.decide(self.app._item(self.app.cases[item["id"]]), "retry")
        task = self.app._next()
        self.assertEqual(len(task), 3)
        with redirect_stderr(io.StringIO()):
            self.app._pause("Codex is unavailable: usage limit", task)
            self.app._pause("Codex is unavailable: usage limit", task)
        self.assertEqual(self.app.backoff, 4 * review_app._PAUSE)
        self.assertIsNone(self.app._next())
        self.assertEqual(self.app._item(task[0])["reason"], "Waiting for the local recovery worker.")
        self.app.pending["accepted"] = ("1", "approve")
        self.app.cases["accepted"] = task[0]
        self.assertEqual(self.app._next()[2], "approve")
        with patch("time.monotonic", return_value=time.monotonic() + 2 * review_app._PAUSE + 1):
            self.assertEqual(self.app._next()[1:], task[1:])

    def escalate(self):
        """Leave the paper with a person after one complete, unsuccessful recovery."""
        self.load(allow_provider=True, auto_retry=True)
        with (
            patch.object(zotero, "check_source"),
            patch.object(layers, "_pass", side_effect=self.unresolved),
        ):
            self.app._recover(*self.app._next())
        return self.load()

    def unresolved(self, job, doc, data, prompt, context, timeout, cancel):
        """An agent that completes every pass and resolves nothing."""
        if prompt == "audit-pdf.md":
            findings = [
                {"page": 1, "block_id": block["id"], "issue": issue}
                for block in doc["pages"][0]["blocks"]
                for issue in block["issues"]
            ]
            report = {"checked_pages": [1], "checked_repairs": [], "verdict": "review"}
            return dict(report, source_sha256=doc["source_sha256"], findings=findings)
        if prompt == "classify-margin.md":
            return {"exclusions": []}
        return {"assessments": []} if prompt == "understand.md" else {"repairs": []}

    def jobs(self):
        return {p.name for p in self.folder.iterdir() if p.is_dir()}

    def test_a_replaced_review_copy_is_removed_and_the_export_stays(self):
        item = self.escalate()
        (first,) = self.jobs() - {self.job.name}
        self.load(allow_provider=True)
        self.decide(self.app._item(self.app.cases[item["id"]]), "retry")
        with patch.object(layers, "_pass", side_effect=self.unresolved):
            second = self.app._recover(*self.app._next())
        # The export is what the batch and Zotero refer to. Only the copy it led to goes.
        self.assertEqual(self.jobs(), {self.job.name, second.name})
        self.assertNotEqual(second.name, first)
        again = self.load()
        self.assertEqual(again["group"], "human")
        self.decide(again, "approve")
        third = self.app._recover(*self.app._next())
        self.assertEqual(self.jobs(), {self.job.name, third.name})
        self.assertTrue(self.load()["readonly"])
        # Nothing indexed and nothing that is not a review copy can be removed this way.
        (third / "indexed.json").write_text("{}")
        for kept in (third, self.job, self.folder / "scholar-unknown", self.folder):
            self.assertFalse(review_app.review_retry.retire(kept))
        self.assertEqual(self.jobs(), {self.job.name, third.name})

    def test_an_export_is_never_removed_whatever_files_it_carries(self):
        retire = review_app.review_retry.retire
        os.utime(self.bundle / "receipt.json", (100, 100))
        newer = self.copy(300)
        info = {"source": json.loads((self.job / "source.json").read_text()), "title": "Verified"}
        for label in ({}, {"copy_of": None}, {"copy_of": self.job.name}, {"copy_of": "../x"}):
            # Exports can hold separately verified titles in the file review copies use.
            (self.job / "review-metadata.json").write_text(json.dumps(dict(info, **label)))
            with self.subTest(label=label):
                self.assertFalse(retire(self.job))
                self.assertEqual(review.prune(self.folder, semantic._review_job)["superseded"], 0)
        self.assertEqual(self.jobs(), {self.job.name, newer.name})
        # A job that any batch names stays, even one labelled as a copy.
        old = self.copy(200)
        entry = {"job": old.name, "source": info["source"], "sha256": self.doc["source_sha256"]}
        batch = self.folder / f"batch-{uuid4()}.json"
        batch.write_text(json.dumps({"format": "scholar.zotero-batch/1", "jobs": [entry]}))
        self.assertFalse(retire(old))
        self.assertEqual(review.prune(self.folder, semantic._review_job)["superseded"], 0)
        batch.write_text("not a manifest")
        self.assertFalse(retire(old))
        batch.unlink()
        self.assertEqual(review.prune(self.folder, semantic._review_job)["superseded"], 1)
        self.assertEqual(self.jobs(), {self.job.name, newer.name})

    def copy(self, age):
        other = self.folder / f"scholar-{uuid4()}"
        shutil.copytree(self.job, other)
        (other / "review-metadata.json").write_text(json.dumps({"copy_of": self.job.name}))
        os.utime(other / "bundle/receipt.json", (age, age))
        return other

    def test_prune_removes_only_review_copies_behind_a_newer_valid_parse(self):
        os.utime(self.bundle / "receipt.json", (100, 100))
        old, new = self.copy(200), self.copy(300)
        damaged = self.copy(400)
        (damaged / "bundle/out/pages/0001.png").write_bytes(b"changed")
        reader = semantic._review_job
        report = review.prune(self.folder, reader, dry_run=True)
        self.assertEqual((report["superseded"], report["removed"], report["invalid"]), (1, False, 1))
        self.assertGreater(report["bytes"], (old / "input.pdf").stat().st_size)
        self.assertEqual(len(self.jobs()), 4)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(semantic.main(["review", str(self.folder), "--prune"]), 0)
        self.assertEqual(json.loads(out.getvalue())["superseded"], 1)
        # The newest copy that validates is kept, with everything newer and the export.
        self.assertEqual(self.jobs(), {self.job.name, new.name, damaged.name})
        self.assertEqual(review.prune(self.folder, reader)["superseded"], 0)
        for arguments in (["--dry-run"], ["--prune", "--serve"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                semantic.main(["review", str(self.folder), *arguments])

    def test_rebuild_checks_only_the_newest_parse_and_only_when_it_changed(self):
        os.utime(self.bundle / "receipt.json", (100, 100))
        new = self.copy(300)
        self.load()
        with patch.object(article, "validate_bundle", wraps=article.validate_bundle) as check:
            self.app.rebuild()
            check.assert_not_called()
            # The manifest is still read and compared with its digest every time.
            document = new / "bundle/out/document.json"
            saved, stamp = document.read_bytes(), document.stat()
            document.write_bytes(saved.replace(b"Cloud", b"Kloud"))
            os.utime(document, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.app.rebuild()
            # The copy fails a full check. The older export is opened in its place.
            self.assertEqual(check.call_count, 2)
            self.assertEqual(self.app.cases.popitem()[1].job, self.job)
            document.write_bytes(saved)
            self.app.rebuild()
            self.assertEqual(check.call_count, 3)
            self.assertEqual(self.app.cases.popitem()[1].job, new)
            (new / "bundle/out/pages/0001.png").write_bytes(b"changed")
            self.app.rebuild()
            # The export was checked above and has not changed since.
            self.assertEqual(check.call_count, 4)
            self.assertEqual(self.app.cases.popitem()[1].job, self.job)

    def test_reviewer_accepts_the_extraction_without_a_provider(self):
        waiting = self.load()
        self.assertTrue(waiting["waiting"])
        self.assertFalse(waiting["acceptable"])
        with self.assertRaises(ValueError):
            self.decide(waiting, "approve")
        self.assertNotIn("waiting", self.load(allow_provider=True, auto_retry=True))
        item = self.escalate()
        self.assertEqual((item["group"], item["acceptable"]), ("human", True))
        self.assertNotIn("waiting", item)
        saved = self.decide(item, "approve", "Matches the source")
        self.assertEqual((saved["group"], saved["decision"]), ("agent", "approve"))
        with patch.object(article, "_execute") as provider:
            fresh = self.app._recover(*self.app._next())
        provider.assert_not_called()
        self.assertEqual(
            json.loads((fresh / "bundle/receipt.json").read_text())["status"], "complete"
        )
        accepted = self.load()
        self.assertTrue(accepted["readonly"])
        self.assertEqual(accepted["reason"], "Accepted by the reviewer. Awaiting indexing.")
        self.assertNotEqual(accepted["group"], "human")
        self.assertIn("Human review (0)", (self.folder / "review.html").read_text())

    def test_reviewer_ignores_only_regions_this_review_showed(self):
        waiting = self.load()
        self.assertFalse(waiting["ignorable"])
        with self.assertRaises(ValueError):
            self.decide(waiting, "retry", ignore=["p1b5"])
        item = self.escalate()
        self.assertEqual((item["ignorable"], item["blockers"], item["ignore"]), (True, [], []))
        for choice, ignore in (
            ("approve", ["p1b1"]),
            ("approve", ["p2"]),
            ("approve", ["p1b5", "p1b5"]),
            ("approve", "p1b5"),
            ("approve", [5]),
            ("replace", ["p1b5"]),
        ):
            with self.subTest(choice=choice, ignore=ignore), self.assertRaises(ValueError):
                self.decide(item, choice, ignore=ignore)
        saved = self.decide(item, "approve", ignore=["p1b5"])
        self.assertEqual(saved["ignore"], ["p1b5"])
        self.load()
        fresh = self.app._recover(*self.app._next())
        doc = json.loads((fresh / "bundle/out/document.json").read_text())
        self.assertEqual(len(doc["pages"][0]["blocks"]), len(self.doc["pages"][0]["blocks"]) - 1)
        self.assertNotIn("figure", {b["content"]["kind"] for b in doc["pages"][0]["blocks"]})

    def test_leaving_out_every_page_is_refused_before_it_is_saved(self):
        item = self.escalate()
        blocks = len(self.doc["pages"][0]["blocks"])
        self.assertEqual(item["content"], {"p1": blocks})
        self.assertFalse(review_retry.revisable(self.doc, ["p1"]))
        self.assertTrue(review_retry.revisable(self.doc, ["p1b5"]))
        # The paper has one page. Without it there is nothing to accept and nothing to check.
        for choice in ("approve", "retry"):
            with self.subTest(choice=choice), self.assertRaises(ValueError):
                self.decide(item, choice, ignore=["p1"])
        self.assertEqual(review_cases.record(self.folder, item["id"])["decision"], "open")
        self.assertEqual(self.decide(item, "approve", ignore=["p1b5"])["ignore"], ["p1b5"])

    def test_reviewer_correction_unblocks_acceptance_of_unreadable_text(self):
        page = self.doc["pages"][0]
        text = next(b for b in page["blocks"] if b["content"]["kind"] == "text")
        ident = text["id"]
        text["content"]["text"] = "Vertical motio[unreadable] through advection"
        text["issues"] = ["unreadable"]
        page["blocks"][4]["issues"] = ["visual"]
        self.flag("visual")
        page["issues"].append("unreadable")
        raw = json.dumps(self.doc).encode()
        (self.bundle / "out/document.json").write_bytes(raw)
        receipt = json.loads((self.bundle / "receipt.json").read_text())
        receipt["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
        (self.bundle / "receipt.json").write_text(json.dumps(receipt))
        item = self.escalate()
        self.assertEqual(
            (item["group"], item["acceptable"], item["blockers"]), ("human", True, [ident])
        )
        texts = {flag["block"]: flag["text"] for flag in item["flags"]}
        self.assertEqual(texts, {ident: text["content"]["text"], "p1b5": None})
        fixed = "Vertical motion through advection"
        for choice, ignore, edit in (
            ("approve", None, None),
            ("approve", None, {ident: "Vertical motio[unreadable]"}),
            ("approve", None, {"p1b5": "No text here"}),
            ("approve", None, {"p1b2": fixed}),
            ("approve", [ident], {ident: fixed}),
            ("approve", None, {ident: " "}),
            ("approve", None, [fixed]),
            ("replace", None, {ident: fixed}),
        ):
            with self.subTest(ignore=ignore, edit=edit), self.assertRaises(ValueError):
                data = {"id": item["id"], "version": item["version"], "decision": choice}
                data.update(note="", **({"edit": edit} if edit is not None else {}))
                self.app.post("/decision", dict(data, **({"ignore": ignore} if ignore else {})))
        data = {"id": item["id"], "version": item["version"], "decision": "approve", "note": ""}
        saved = self.app.post("/decision", dict(data, edit={ident: fixed}))["item"]
        self.assertEqual(saved["edit"], {ident: fixed})
        self.load()
        fresh = self.app._recover(*self.app._next())
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        block = next(b for b in doc["pages"][0]["blocks"] if b["id"] == ident)
        self.assertEqual((block["content"]["text"], block["method"]), (fixed, "manual"))

    def test_missing_cells_are_editable_without_replacing_the_table(self):
        page = self.doc["pages"][0]
        page["blocks"][4]["issues"] = []
        table = page["blocks"][5]
        cells = table["content"]["cells"]
        cells[4]["text"] = None
        cells[8]["text"] = "0.[unreadable]"
        table["issues"] = ["table", "unreadable"]
        page["issues"] = list(table["issues"])
        self.save_partial()
        item = self.escalate()
        (flag,) = item["flags"]
        first, second = "p1b6:r2c2", "p1b6:r3c3"
        self.assertEqual([c["key"] for c in flag["cells"]], [first, second])
        self.assertEqual(item["blockers"], ["p1b6"])
        data = {"id": item["id"], "version": item["version"], "decision": "approve", "note": ""}
        edits = {first: "3.5 × 10¹", second: "0.65"}
        for invalid in (
            {"edit": {first: "35"}},
            {"edit": {**edits, second: " "}},
            {"edit": {**edits, second: "[unreadable]"}},
            {"edit": {**edits, "p1b6:r2c3": "0"}},
            {"edit": {**edits, "p1b6:r9c2": "1"}},
            {"edit": {"p1b6": "replacement"}},
            {"edit": edits, "ignore": ["p1b6"]},
            {"edit": edits, "ignore": ["p1"]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.app.post("/decision", {**data, **invalid})
        draft = self.app.post("/decision", dict(data, decision="open", edit={first: "35"}))["item"]
        self.assertEqual(self.load()["edit"], {first: "35"})
        self.assertIsNone(self.app._next())
        with self.assertRaises(ValueError):
            self.app.post("/decision", dict(data, edit=edits))
        self.app.post("/decision", dict(data, version=draft["version"], edit=edits))
        self.load()
        fresh = self.app._recover(*self.app._next())
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        result = doc["pages"][0]["blocks"][5]
        self.assertEqual((result["method"], result["issues"]), ("manual", []))
        self.assertIn(review_retry.CORRECTED, doc["producer"]["tools"])
        self.assertIsNone(cells[4]["text"])
        expected = [dict(c) for c in cells]
        expected[4]["text"], expected[8]["text"] = edits[first], edits[second]
        self.assertEqual(result["content"], dict(table["content"], cells=expected))

    def test_table_blank_requires_explicit_edit_and_partial_retry_preserves_missing_cells(self):
        page = self.doc["pages"][0]
        page["blocks"][4]["issues"] = []
        cells = page["blocks"][5]["content"]["cells"]
        cells[4]["text"] = cells[8]["text"] = None
        self.flag("unreadable", index=5)
        revised = review_retry._corrected(self.doc, {"p1b6:r2c2": ""})
        table = revised["pages"][0]["blocks"][5]
        self.assertEqual(table["content"]["cells"][4]["text"], "")
        self.assertIsNone(table["content"]["cells"][8]["text"])
        self.assertEqual(table["issues"], ["unreadable"])
        self.assertTrue(review_retry.acceptable(revised, edit={"p1b6:r3c3": "0.65"}))

    def test_table_only_review_offers_correction_even_when_omission_is_impossible(self):
        page = self.doc["pages"][0]
        table = page["blocks"][5]
        table["id"] = "p1b1"
        page["blocks"] = [table]
        table["content"]["cells"][8]["text"] = None
        self.flag("table", index=0)
        item = self.escalate()
        self.assertTrue(item["acceptable"])
        with self.assertRaises(ValueError):
            self.decide(item, "approve", ignore=["p1b1"])
        data = {"id": item["id"], "version": item["version"], "decision": "approve", "note": ""}
        self.app.post("/decision", dict(data, edit={"p1b1:r3c3": "0.65"}))
        fresh = self.app._recover(*self.app._next())
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        self.assertEqual(doc["pages"][0]["blocks"][0]["content"]["cells"][8]["text"], "0.65")

    def test_reviewer_correction_unblocks_acceptance_of_an_unreadable_equation(self):
        page = self.doc["pages"][0]
        block = next(b for b in page["blocks"] if b["content"]["kind"] == "equation")
        ident = block["id"]
        block["content"]["text"] = "f = N_cloud / N_total [unreadable]"
        block["content"]["latex"] = None
        block["issues"] = ["math", "unreadable"]
        page["blocks"][4]["issues"] = ["visual"]
        self.flag("visual")
        page["issues"].extend(["math", "unreadable"])
        raw = json.dumps(self.doc).encode()
        (self.bundle / "out/document.json").write_bytes(raw)
        receipt = json.loads((self.bundle / "receipt.json").read_text())
        receipt["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
        (self.bundle / "receipt.json").write_text(json.dumps(receipt))
        item = self.escalate()
        self.assertEqual((item["group"], item["blockers"]), ("human", [ident]))
        texts = {flag["block"]: flag["text"] for flag in item["flags"]}
        self.assertEqual(texts, {ident: block["content"]["text"], "p1b5": None})
        fixed = "f = N_{\\mathrm{cloud}} / N_{\\mathrm{total}}"
        for edit in (
            None,
            {ident: "f = N_cloud / N_total [unreadable]"},
            {"p1b5": "Tables are not corrected here"},
            {ident: " "},
        ):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                data = {"id": item["id"], "version": item["version"], "decision": "approve"}
                self.app.post("/decision", dict(data, **({"edit": edit} if edit is not None else {})))
        data = {"id": item["id"], "version": item["version"], "decision": "approve", "note": ""}
        saved = self.app.post("/decision", dict(data, edit={ident: fixed}))["item"]
        self.assertEqual(saved["edit"], {ident: fixed})
        self.load()
        fresh = self.app._recover(*self.app._next())
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        corrected = next(b for b in doc["pages"][0]["blocks"] if b["id"] == ident)
        self.assertEqual(
            (corrected["content"]["text"], corrected["content"]["latex"], corrected["method"]),
            (fixed, fixed, "manual"),
        )

    def test_reviewer_correction_unblocks_acceptance_of_an_unreadable_figure(self):
        page = self.doc["pages"][0]
        block = next(b for b in page["blocks"] if b["content"]["kind"] == "figure")
        ident = block["id"]
        block["content"]["labels"][2] = "[unreadable]"
        block["issues"] = ["unreadable"]
        page["blocks"][4]["issues"] = ["visual"]
        self.flag("visual")
        page["issues"].append("unreadable")
        raw = json.dumps(self.doc).encode()
        (self.bundle / "out/document.json").write_bytes(raw)
        receipt = json.loads((self.bundle / "receipt.json").read_text())
        receipt["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
        (self.bundle / "receipt.json").write_text(json.dumps(receipt))
        item = self.escalate()
        self.assertEqual((item["group"], item["blockers"]), ("human", [ident]))
        texts = {flag["block"]: flag["text"] for flag in item["flags"]}
        # The reviewer reads the figure as its labels, one line per label.
        self.assertEqual(texts[ident], "\n".join(block["content"]["labels"]))
        labels = list(block["content"]["labels"])
        labels[2] = "Pole"
        fixed = "\n".join(labels)
        for edit in (
            None,
            {ident: "Pole\n[unreadable]"},
            {ident: " "},
            {"p1b2": "Not a flagged region"},
        ):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                data = {"id": item["id"], "version": item["version"], "decision": "approve"}
                self.app.post("/decision", dict(data, **({"edit": edit} if edit is not None else {})))
        data = {"id": item["id"], "version": item["version"], "decision": "approve", "note": ""}
        saved = self.app.post("/decision", dict(data, edit={ident: fixed}))["item"]
        self.assertEqual(saved["edit"], {ident: fixed})
        self.load()
        fresh = self.app._recover(*self.app._next())
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        corrected = next(b for b in doc["pages"][0]["blocks"] if b["id"] == ident)
        self.assertEqual(corrected["content"]["labels"], labels)
        self.assertEqual((corrected["method"], corrected["issues"]), ("manual", []))

    def test_restart_keeps_queued_requests_and_failures_return_to_the_reviewer(self):
        item = self.escalate()
        self.decide(item, "approve")
        self.load()
        self.app.pending = {"other": ("1", "retry"), **self.app.pending}
        self.app.cases["other"] = self.app.cases[item["id"]]
        case, _, choice = self.app._next()
        self.assertEqual((case.key, choice), (item["id"], "approve"))
        self.assertEqual(self.app._next()[2], "retry")
        self.assertIsNone(self.app._next())
        self.load(allow_provider=True)
        self.decide(self.decide(self.app._item(case), "open"), "retry")
        self.load()
        self.assertIsNone(self.app._next())
        self.load(allow_provider=True)

        def fail(*args, **options):
            self.app.stopped = True
            raise ValueError("offline")

        with patch.object(review_app.review_retry, "run", side_effect=fail) as run:
            self.app.work()
        run.assert_called_once()
        (failed,) = json.loads(self.app.get("/items")[1])["items"]
        self.assertEqual((failed["group"], failed["decision"]), ("human", "retry"))
        self.assertIn("did not complete", failed["reason"])

    def test_audited_uncertainty_is_readonly_and_does_not_upload(self):
        item = self.load(allow_provider=True)
        self.assertTrue(item["eligible"])
        self.decide(item, "accept")
        attr = {
            "name": "interpretation",
            "status": "unknown",
            "value": None,
            "sources": [],
            "reason": "Faded",
        }
        replies = [
            {"assessments": [{"block_id": "p1b5", "attributes": [attr]}]},
            {
                "source_sha256": self.doc["source_sha256"],
                "checked_pages": [1],
                "checked_repairs": ["p1b5"],
                "verdict": "pass",
                "findings": [],
            },
        ]
        with patch.object(layers, "_pass", side_effect=replies):
            self.app._recover(*self.app._next())
        repaired = self.load()
        self.assertTrue(repaired["readonly"])
        self.assertEqual(repaired["group"], "accepted")
        self.assertIn("Faded", repaired["flags"][0]["excerpt"])
        with self.assertRaises(ValueError):
            self.decide(repaired, "retry")
        self.assertFalse(list(self.folder.glob("*/indexed.json")))
