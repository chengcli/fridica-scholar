"""Exercise review decisions without a live provider, library or Zotero profile."""

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from fridica_scholar import article, layers, review_retry, zotero

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/p4/example"
RECOVERY = ["recover-text.md", "recover-visual.md", "recover-sections.md"]
FULL_RETRY = [*RECOVERY, "understand.md", "audit-pdf.md"]


class ReviewRetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = Path(tmp.name) / zotero.JOBS / f"scholar-{uuid4()}"
        self.job.mkdir(parents=True)
        self.source = {
            "manager": "zotero",
            "library": "users/42",
            "key": "PARENT23",
            "attachment_key": "ATTACH23",
            "version": 1,
        }
        (self.job / "source.json").write_text(json.dumps(self.source))
        pdf = self.job / "input.pdf"
        shutil.copyfile(EXAMPLE / "input.pdf", pdf)
        bundle = self.job / "bundle"
        self.doc = article.validate_bundle(EXAMPLE, source=pdf, destination=bundle)
        self.page = self.doc["pages"][0]
        self.page.update(state="partial", issues=["visual"])
        self.page["blocks"][4]["issues"] = ["visual"]
        raw = json.dumps(self.doc).encode()
        (bundle / "out/document.json").write_bytes(raw)
        receipt = {
            "status": "partial",
            "errors": ["page"],
            "page_count": 1,
            "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        }
        (bundle / "receipt.json").write_text(json.dumps(receipt))
        self.args = {
            "job": self.job,
            "source": self.source,
            "source_sha256": self.doc["source_sha256"],
            "manifest_sha256": receipt["manifest_sha256"],
            "accept": True,
            "allow_provider": True,
            "still_current": lambda: True,
        }

    def test_assessment_requires_only_interpretation_issues(self):
        self.assertTrue(review_retry.eligible(self.doc))
        self.page["blocks"][3]["issues"] = ["math"]
        self.page["issues"].append("math")
        self.assertTrue(review_retry.eligible(self.doc))
        self.page["issues"].append("geometry")
        self.assertFalse(review_retry.eligible(self.doc))
        self.page["issues"].remove("geometry")
        self.page["blocks"][0]["issues"] = ["math"]
        self.assertFalse(review_retry.eligible(self.doc))
        self.page["blocks"][0]["issues"] = []
        self.doc["producer"]["tools"].append(layers._PENDING)
        self.assertFalse(review_retry.eligible(self.doc))

    def test_accept_assesses_and_audits_in_a_new_job(self):
        attr = {
            "name": "interpretation",
            "status": "unknown",
            "value": None,
            "sources": [],
            "reason": "No reliable interpretation.",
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
        with patch.object(layers, "_pass", side_effect=replies) as provider:
            fresh = review_retry.run(**self.args)
        self.assertEqual(
            [c.args[3] for c in provider.call_args_list], ["understand.md", "audit-pdf.md"]
        )
        self.assertNotEqual(fresh, self.job)
        self.assertEqual(json.loads((fresh / "source.json").read_bytes()), self.source)
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        self.assertEqual(doc["pages"][0]["blocks"][4]["attributes"], [attr])
        old = article.validate_bundle(self.job / "bundle", allow_partial=True)
        self.assertEqual(old, self.doc)

    def unresolved(self, *audits, fail=None, accept=False):
        """Return a distinct retry with no edits and findings from each successive audit."""
        self.passes = []
        self.targets = []
        findings = iter(audits)

        def respond(job, doc, data, prompt, context, timeout, cancel):
            self.passes.append(prompt)
            if prompt == fail:
                raise OSError
            if prompt in RECOVERY:
                self.targets.append(list(context))
                return {"repairs": []}
            if prompt == "understand.md":
                return {"assessments": []}
            self.assertEqual(prompt, "audit-pdf.md")
            return {
                "source_sha256": doc["source_sha256"],
                "checked_pages": [1],
                "checked_repairs": [],
                "verdict": "review",
                "findings": [
                    {"page": 1, "block_id": block, "issue": issue}
                    for block, issue in [("p1b5", "visual"), *next(findings, [])]
                ],
            }

        with patch.object(layers, "_pass", side_effect=respond):
            return review_retry.run(**dict(self.args, accept=accept))

    def exhausted(self, job, **overrides):
        raw = (job / "bundle/out/document.json").read_bytes()
        params = {
            "job": job,
            "source_sha256": self.args["source_sha256"],
            "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "doc": json.loads(raw),
        }
        return review_retry.exhausted(**(params | overrides))

    def test_exhaustion_requires_complete_recovery_and_matching_evidence(self):
        self.assertFalse(self.exhausted(self.job))
        fresh = self.unresolved()
        self.assertEqual(self.passes, FULL_RETRY)
        self.assertTrue(self.exhausted(fresh))
        self.assertFalse(self.exhausted(fresh, source_sha256="0" * 64))
        self.assertFalse(self.exhausted(fresh, manifest_sha256="0" * 64))
        self.page["issues"].append("geometry")
        self.assertFalse(self.exhausted(fresh, doc=self.doc))
        pdf = fresh / "input.pdf"
        original = pdf.read_bytes()
        pdf.write_bytes(original + b"\n")
        self.assertFalse(self.exhausted(fresh))
        pdf.write_bytes(original)
        receipt = fresh / "bundle/receipt.json"
        info = json.loads(receipt.read_bytes())
        receipt.write_text(json.dumps(dict(info, manifest_sha256="0" * 64)))
        self.assertFalse(self.exhausted(fresh))

    def test_incomplete_attempts_do_not_escalate_to_a_human(self):
        for fail in [*RECOVERY, "understand.md"]:
            with self.subTest(fail=fail):
                self.assertFalse(self.exhausted(self.unresolved(fail=fail)))
        self.assertFalse(self.exhausted(self.unresolved(accept=True)))
        with patch.object(layers, "_MAX_ASSESSMENTS", 0):
            omitted = self.unresolved()
        self.assertNotIn("understand.md", self.passes)
        self.assertFalse(self.exhausted(omitted))
        # A page-only finding can have the same code as an existing block issue.
        for finding in [(None, "geometry"), (None, "visual"), ("p1b5", "tool")]:
            with self.subTest(finding=finding):
                self.assertFalse(self.exhausted(self.unresolved([finding], [finding])))

    def test_new_audit_issues_get_one_bounded_recovery_round(self):
        first = [("p1b3", "math")]
        for more in [[], [("p1b2", "math")]]:
            with self.subTest(more=more):
                fresh = self.unresolved(first, first + more)
                self.assertEqual(self.passes.count("audit-pdf.md"), 2)
                self.assertEqual(sum("p1b3" in ids for ids in self.targets), 3)
                self.assertEqual(self.exhausted(fresh), not more)

    def test_same_issue_on_a_changed_region_needs_new_recovery(self):
        trace = layers.RecoveryTrace()
        targets = ["p1b5"]
        self.assertEqual(trace.select(self.doc, "recover-sections.md", targets), targets)
        self.assertEqual(trace.select(self.doc, "recover-sections.md", targets), [])
        self.page["blocks"][4]["bbox_pt"][0] += 1
        self.assertEqual(trace.select(self.doc, "recover-sections.md", targets), targets)

    def test_retry_preserves_a_partial_result_on_failed_audit(self):
        fresh = self.unresolved(fail="audit-pdf.md")
        self.assertEqual(self.passes, FULL_RETRY)
        doc = article.validate_bundle(
            fresh / "bundle", source=fresh / "input.pdf", allow_partial=True
        )
        self.assertIn(layers._PENDING, doc["producer"]["tools"])
        self.assertEqual(doc["pages"][0]["state"], "partial")
        self.assertFalse((fresh / "indexed.json").exists())
        self.assertFalse(self.exhausted(fresh))

    def test_stale_or_unauthorized_decisions_do_not_start_work(self):
        with patch.object(layers, "_pass") as provider:
            for override in (
                {"allow_provider": False},
                {"still_current": lambda: False},
                {"source_sha256": "0" * 64},
                {"manifest_sha256": "0" * 64},
                {"source": dict(self.source, version=2)},
            ):
                with self.subTest(override=override), self.assertRaises(ValueError):
                    review_retry.run(**(self.args | override))
            receipt = {"parse_id": str(uuid4()), "source_sha256": self.doc["source_sha256"]}
            (self.job / "indexed.json").write_text(json.dumps(receipt))
            with self.assertRaises(ValueError):
                review_retry.run(**self.args)
        provider.assert_not_called()
        self.assertEqual(list(self.job.parent.iterdir()), [self.job])

    def test_reopened_decision_discards_work_before_publication(self):
        with (
            patch.object(layers, "_pass", side_effect=OSError),
            self.assertRaises(ValueError),
        ):
            review_retry.run(**dict(self.args, still_current=Mock(side_effect=[True, False])))
        self.assertEqual(list(self.job.parent.iterdir()), [self.job])
