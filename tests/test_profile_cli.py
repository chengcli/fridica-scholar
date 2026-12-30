import unittest

from fridica_scholar import profile_cli


class FakeLibrary:
    """Replay a run that fails once, waits, then finishes its two tasks."""

    def __init__(self, script):
        self.script = list(script)
        self.steps = []
        self.run = {"id": "run", "state": "ready", "step": 0, "reason": None, "tasks": []}

    def profile_run(self, run_id):
        return dict(self.run)

    def advance_profile_run(self, run_id, step):
        self.steps.append(step)
        state, reason, done = self.script.pop(0)
        if done:
            self.run["tasks"] = self.run["tasks"] + [{"subject": done, "state": "done"}]
            self.run["step"] += 1
        self.run.update(state=state, reason=reason)
        return dict(self.run)


class ProfileCliTests(unittest.TestCase):
    def test_advance_repeats_the_same_step_after_a_brief_failure(self):
        db = FakeLibrary(
            [
                ("paused", "ORCID request failed", None),
                ("ready", None, "orcid"),
                ("complete", None, "compare"),
            ]
        )
        naps, seen = [], []
        run = profile_cli.advance(db, "run", sleep=naps.append, report=seen.append)
        self.assertEqual(run["state"], "complete")
        self.assertEqual(db.steps, [0, 0, 1])
        self.assertEqual(naps, [5])
        self.assertEqual([task["subject"] for task in seen], ["orcid", "compare"])

    def test_advance_never_waits_out_a_budget_or_a_long_outage(self):
        db = FakeLibrary([("paused", "budget", None)])
        naps = []
        self.assertEqual(profile_cli.advance(db, "run", sleep=naps.append)["reason"], "budget")
        self.assertEqual(naps, [])

        db = FakeLibrary([("paused", "Wikidata request failed", None)] * 4)
        run = profile_cli.advance(db, "run", wait=12, sleep=naps.append)
        self.assertEqual((run["state"], naps), ("paused", [5, 5, 2]))
        self.assertEqual(db.steps, [0, 0, 0, 0])

    def test_status_lists_each_part_and_what_waits_for_review(self):
        class Profile:
            def profile(self, author):
                return {
                    "author": {"id": author, "name": "Mira Chen", "orcid": None, "aliases": []},
                    "sections": [
                        {"section": "identity", "state": "current", "reason": None},
                        {"section": "employment", "state": "review", "reason": "1 awaiting a decision"},
                    ],
                    "positions": [
                        {"id": "p1", "revision": 2, "status": "accepted", "kind": "doctoral",
                         "institution": {"name": "Example Tech"}, "title": None,
                         "start_year": 2006, "end_year": 2011},
                        {"id": "p2", "revision": 1, "status": "corroborated", "kind": "faculty",
                         "institution": {"name": "University of Example"}, "title": "Professor",
                         "start_year": 2019, "end_year": None},
                    ],
                }

            def profile_queue(self):
                return [
                    {"author": {"id": "other"}, "run": {"id": "r0"}},
                    {"author": {"id": "a1"}, "run": {"id": "r1", "state": "complete"}},
                ]

        report = profile_cli.status(Profile(), "a1")
        self.assertEqual(
            report["sections"],
            {"identity": "current", "employment": "review (1 awaiting a decision)"},
        )
        self.assertEqual(report["positions"]["corroborated"], 1)
        self.assertEqual([p["id"] for p in report["waiting"]], ["p2"])
        self.assertEqual(report["run"]["id"], "r1")


if __name__ == "__main__":
    unittest.main()
