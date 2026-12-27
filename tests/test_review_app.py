"""Exercise the private review workspace with a synthetic paper and no live services."""

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fridica_scholar import article, layers, review_app, semantic, zotero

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

    def flag(self, issue):
        page = self.doc["pages"][0]
        page.update(state="partial", issues=[issue])
        page["blocks"][4]["issues"] = [issue]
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

    def decide(self, item, decision, note=""):
        data = {"id": item["id"], "version": item["version"], "decision": decision, "note": note}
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
        self.assertIsNone(self.app._next())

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
