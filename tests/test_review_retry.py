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

    def test_layout_recheck_rejects_scientific_gaps_and_tool_failures(self):
        self.assertTrue(review_retry.can_recheck(self.doc))
        for issue in ("math", "unreadable", "table", "tool", "limit"):
            self.page["issues"] = ["visual", issue]
            self.assertFalse(review_retry.can_recheck(self.doc))
            self.page["blocks"][2]["issues"] = [issue]
            if issue == "unreadable":
                self.assertTrue(review_retry.can_recheck(self.doc))
                self.assertEqual(review_retry.recheck_key(self.doc), "proofread")
                with patch.dict(self.page["blocks"][2]["content"], {"text": "A [unreadable] gap."}):
                    self.assertFalse(review_retry.can_recheck(self.doc))
                self.page["blocks"][2]["issues"] = []
                continue
            self.assertFalse(review_retry.can_recheck(self.doc))
            self.page["blocks"][2]["issues"] = []
        self.page["issues"] = ["visual"]
        self.page["blocks"][4]["content"]["labels"].append("[unreadable]")
        self.assertFalse(review_retry.can_recheck(self.doc))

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
            if prompt in RECOVERY or prompt == "restore-prose.md":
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

    def test_human_review_requires_the_prose_pass_on_the_exact_remaining_gap(self):
        block = self.page["blocks"][2]
        block["content"]["text"] = "The exper[unreadable] was repeated in winter."
        block["issues"] = ["unreadable"]
        self.page["issues"].append("unreadable")
        self.args["manifest_sha256"] = self.save(self.doc)
        finding = ("p1b3", "unreadable")
        fresh = self.unresolved([finding])
        self.assertEqual(self.passes, [*RECOVERY, "restore-prose.md", "understand.md", "audit-pdf.md"])
        self.assertEqual(self.targets[-1], ["p1b3"])
        self.assertTrue(self.exhausted(fresh))
        trace = fresh / "review-exhaustion.json"
        old = json.loads(trace.read_bytes())
        old["passes"] = [p for p in old["passes"] if p[2] != "restore-prose.md"]
        trace.write_bytes(layers._encode(old))
        self.assertFalse(self.exhausted(fresh))
        self.assertFalse(self.exhausted(self.unresolved([finding], fail="restore-prose.md")))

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

    def approve(self, **changes):
        args = {k: v for k, v in self.args.items() if k not in ("accept", "allow_provider")}
        return review_retry.approve(**dict(args, **changes))

    def test_reviewer_acceptance_clears_flags_without_a_provider_or_content_change(self):
        original = (self.job / "bundle/out/document.json").read_bytes()
        with patch.object(article, "_execute") as provider:
            fresh = self.approve()
        provider.assert_not_called()
        self.assertEqual((self.job / "bundle/out/document.json").read_bytes(), original)
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        self.assertEqual(doc["producer"]["tools"][-1], review_retry.ACCEPTED)
        for page, before in zip(doc["pages"], json.loads(original)["pages"]):
            self.assertEqual((page["state"], page["issues"]), ("ok", []))
            self.assertEqual(
                [b["content"] for b in page["blocks"]], [b["content"] for b in before["blocks"]]
            )
        self.assertEqual(json.loads((fresh / "source.json").read_text()), self.source)
        self.assertEqual(
            json.loads((fresh / "review-metadata.json").read_text())["source_sha256"],
            self.doc["source_sha256"],
        )
        for stale in ({"manifest_sha256": "0" * 64}, {"still_current": lambda: False}):
            with self.assertRaises(ValueError):
                self.approve(**stale)
        self.assertEqual(len(list(self.job.parent.glob("scholar-*"))), 2)

    def test_reviewer_cannot_accept_missing_or_unaudited_content(self):
        self.assertTrue(review_retry.acceptable(self.doc))

        def changed(edit):
            doc = json.loads(json.dumps(self.doc))
            edit(doc, doc["pages"][0])
            return doc

        def placeholder(doc, page):
            block = next(b for b in page["blocks"] if b["content"]["kind"] == "text")
            block["content"]["text"] = "Zonal [unreadable] winds"

        def equation(doc, page):
            block = next(b for b in page["blocks"] if b["content"]["kind"] == "equation")
            block["content"]["latex"] = None

        for edit in (
            placeholder,
            equation,
            lambda doc, page: page["issues"].append("limit"),
            lambda doc, page: page.update(blocks=[]),
            lambda doc, page: doc["producer"]["tools"].append(layers._PENDING),
        ):
            self.assertFalse(review_retry.acceptable(changed(edit)))
        (self.job / "bundle/out/document.json").write_bytes(
            json.dumps(changed(placeholder)).encode()
        )
        with self.assertRaises(ValueError):
            self.approve()
        self.assertEqual(len(list(self.job.parent.glob("scholar-*"))), 1)

    def save(self, doc):
        raw = json.dumps(doc).encode()
        (self.job / "bundle/out/document.json").write_bytes(raw)
        receipt = json.loads((self.job / "bundle/receipt.json").read_text())
        receipt["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
        (self.job / "bundle/receipt.json").write_text(json.dumps(receipt))
        return receipt["manifest_sha256"]

    def test_reviewer_leaves_out_a_region_or_page_outside_the_article(self):
        before = [b["content"] for b in self.page["blocks"]]
        fresh = self.approve(ignore=["p1b5"])
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        (page,) = doc["pages"]
        self.assertEqual([b["id"] for b in page["blocks"]][3:5], ["p1b4", "p1b5"])
        self.assertEqual([b["content"] for b in page["blocks"]], before[:4] + before[5:])
        self.assertEqual(
            doc["producer"]["tools"][-2:], [review_retry.IGNORED, review_retry.ACCEPTED]
        )
        # A paper needs content. An unknown region never widens what is left out.
        for ignore in (["p1"], ["p1b99"], ["p2"]):
            self.assertFalse(review_retry.acceptable(self.doc, ignore))
            with self.assertRaises(ValueError):
                self.approve(ignore=ignore)

        text = next(b for b in self.page["blocks"] if b["content"]["kind"] == "text")
        text["content"]["text"] = "Cover [unreadable] page"
        text["issues"] = ["unreadable"]
        self.page["issues"].append("unreadable")
        self.assertEqual(review_retry.blocking(self.doc), [text["id"]])
        self.assertFalse(review_retry.acceptable(self.doc))
        self.assertTrue(review_retry.acceptable(self.doc, [text["id"]]))
        fresh = self.approve(manifest_sha256=self.save(self.doc), ignore=[text["id"]])
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        self.assertNotIn("[unreadable]", json.dumps(doc))

    def test_ignored_regions_keep_references_between_retained_blocks_valid(self):
        blocks = self.page["blocks"]
        texts = [b for b in blocks if b["content"]["kind"] == "text"]
        first, second, third = texts[0], texts[1], texts[2]
        third["continues"] = second["id"]
        attribute = {
            "name": "caption",
            "status": "observed",
            "value": "Bands",
            "sources": [second["id"], third["id"]],
            "reason": "Stated nearby",
        }
        blocks[4]["attributes"] = [attribute]
        kept = review_retry._ignored(self.doc, [first["id"]])["pages"][0]["blocks"]
        self.assertEqual([b["id"] for b in kept], [f"p1b{n}" for n in range(1, len(blocks))])
        moved = {b["id"]: kept[i]["id"] for i, b in enumerate(b for b in blocks if b is not first)}
        self.assertEqual(kept[blocks.index(third) - 1]["continues"], moved[second["id"]])
        figure = kept[3]
        self.assertEqual(
            figure["attributes"][0]["sources"], [moved[second["id"]], moved[third["id"]]]
        )
        dropped = review_retry._ignored(self.doc, [second["id"]])["pages"][0]["blocks"]
        self.assertNotIn("continues", next(b for b in dropped if b["content"] == third["content"]))
        with self.assertRaises(ValueError):
            review_retry._ignored(self.doc, [second["id"], third["id"]])
        self.assertEqual(third["continues"], second["id"])

    def test_retry_never_sends_ignored_content_and_skips_the_agent_when_nothing_is_left(self):
        text = next(b for b in self.page["blocks"] if b["content"]["kind"] == "text")
        text["issues"] = ["order"]
        self.page["issues"].append("order")
        args = dict(self.args, accept=False, manifest_sha256=self.save(self.doc))
        seen = []

        def reply(job, doc, data, prompt, context, timeout, cancel):
            seen.append(json.dumps(doc))
            if prompt == "audit-pdf.md":
                report = {"checked_pages": [1], "checked_repairs": [], "verdict": "pass"}
                return dict(report, source_sha256=doc["source_sha256"], findings=[])
            if prompt == "classify-margin.md":
                return {"exclusions": []}
            return {"assessments": []} if prompt == "understand.md" else {"repairs": []}

        with patch.object(layers, "_pass", side_effect=reply):
            review_retry.run(**args, ignore=["p1b5"])
        self.assertTrue(seen)
        self.assertFalse(any("Three horizontal bars" in doc for doc in seen))
        with patch.object(layers, "_pass") as provider:
            fresh = review_retry.run(**args, ignore=["p1b5", text["id"]])
        provider.assert_not_called()
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        self.assertEqual(len(doc["pages"][0]["blocks"]), len(self.page["blocks"]) - 2)

    def test_reviewer_corrects_text_the_parser_could_not_read(self):
        text = next(b for b in self.page["blocks"] if b["content"]["kind"] == "text")
        ident = text["id"]
        text["content"]["text"] = "Vertical motio[unreadable] through advection"
        text["issues"] = ["unreadable"]
        self.page["issues"].append("unreadable")
        manifest = self.save(self.doc)
        fixed = {ident: "Vertical motion through advection"}
        self.assertTrue(review_retry.acceptable(self.doc, edit=fixed))
        for bad in (
            {ident: "Vertical motio[UNREADABLE] through advection"},
            {ident: "  "},
            {ident: "x" * (review_retry.MAX_TEXT + 1)},
            {"p1b99": "Unknown"},
        ):
            with self.subTest(bad=bad):
                self.assertFalse(review_retry.acceptable(self.doc, edit=bad))
        with patch.object(article, "_execute") as provider:
            fresh = self.approve(manifest_sha256=manifest, edit=fixed)
        provider.assert_not_called()
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        block = doc["pages"][0]["blocks"][self.page["blocks"].index(text)]
        self.assertEqual((block["content"]["text"], block["method"]), (fixed[ident], "manual"))
        self.assertEqual(
            doc["producer"]["tools"][-2:], [review_retry.CORRECTED, review_retry.ACCEPTED]
        )

        seen = []

        def reply(job, doc, data, prompt, context, timeout, cancel):
            seen.append(doc)
            if prompt == "audit-pdf.md":
                report = {"checked_pages": [1], "checked_repairs": [], "verdict": "review"}
                finding = {"page": 1, "block_id": "p1b5", "issue": "visual"}
                return dict(report, source_sha256=doc["source_sha256"], findings=[finding])
            return {"assessments": []} if prompt == "understand.md" else {"repairs": []}

        args = dict(self.args, accept=False, manifest_sha256=manifest)
        with patch.object(layers, "_pass", side_effect=reply):
            review_retry.run(**args, edit=fixed)
        sent = next(b for b in seen[0]["pages"][0]["blocks"] if b["id"] == ident)
        self.assertEqual((sent["content"]["text"], sent["issues"]), (fixed[ident], []))
        self.assertEqual(seen[0]["pages"][0]["issues"], ["visual"])

    def test_reviewer_corrects_an_equation_the_parser_could_not_read(self):
        block = next(b for b in self.page["blocks"] if b["content"]["kind"] == "equation")
        ident = block["id"]
        block["content"]["text"] = "f = N_cloud / N_total [unreadable]"
        block["content"]["latex"] = None
        block["issues"] = ["math", "unreadable"]
        self.page["issues"].extend(["math", "unreadable"])
        self.assertEqual(review_retry.blocking(self.doc), [ident])
        self.assertFalse(review_retry.acceptable(self.doc))
        manifest = self.save(self.doc)
        fixed = {ident: "f = N_{\\mathrm{cloud}} / N_{\\mathrm{total}}"}
        for bad in (
            {ident: "f = N_cloud / [unreadable]"},
            {ident: "  "},
            {"p1b6": "Tables are not corrected here"},
        ):
            with self.subTest(bad=bad):
                self.assertFalse(review_retry.acceptable(self.doc, edit=bad))
        self.assertTrue(review_retry.acceptable(self.doc, edit=fixed))
        with patch.object(article, "_execute") as provider:
            fresh = self.approve(manifest_sha256=manifest, edit=fixed)
        provider.assert_not_called()
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        corrected = doc["pages"][0]["blocks"][self.page["blocks"].index(block)]
        # Whatever the reviewer read is both representations of the equation.
        self.assertEqual(
            (corrected["content"]["text"], corrected["content"]["latex"]),
            (fixed[ident], fixed[ident]),
        )
        self.assertEqual((corrected["method"], corrected["issues"]), ("manual", []))
        self.assertEqual(doc["producer"]["tools"][-2:], [review_retry.CORRECTED, review_retry.ACCEPTED])

    def test_reviewer_corrects_a_figure_the_parser_could_not_read(self):
        figure = next(b for b in self.page["blocks"] if b["content"]["kind"] == "figure")
        ident = figure["id"]
        figure["content"]["labels"][2] = "[unreadable]"
        figure["issues"] = ["unreadable"]
        self.page["issues"].append("unreadable")
        self.assertEqual(review_retry.blocking(self.doc), [ident])
        self.assertFalse(review_retry.acceptable(self.doc))
        manifest = self.save(self.doc)
        labels = list(figure["content"]["labels"])
        labels[2] = "Pole"
        fixed = {ident: "\n".join(labels)}
        for bad in (
            {ident: "Pole\n[unreadable]"},
            {ident: "  "},
            {"p1b6": "Tables are not corrected here"},
        ):
            with self.subTest(bad=bad):
                self.assertFalse(review_retry.acceptable(self.doc, edit=bad))
        self.assertTrue(review_retry.acceptable(self.doc, edit=fixed))
        with patch.object(article, "_execute") as provider:
            fresh = self.approve(manifest_sha256=manifest, edit=fixed)
        provider.assert_not_called()
        doc = article.validate_bundle(fresh / "bundle", source=fresh / "input.pdf")
        corrected = doc["pages"][0]["blocks"][self.page["blocks"].index(figure)]
        # One corrected label per line of what the reviewer read replaced the labels.
        self.assertEqual(corrected["content"]["labels"], labels)
        self.assertEqual((corrected["method"], corrected["issues"]), ("manual", []))
        self.assertEqual(doc["producer"]["tools"][-2:], [review_retry.CORRECTED, review_retry.ACCEPTED])
