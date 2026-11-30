import tempfile
import unittest
from pathlib import Path

from af_engine.recovery import recover
from af_engine.state import StateStore


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def job_with_intent(self, job_id, op):
        job = self.store.create(job_id, job_id)
        self.store.begin_intent(job, op, {})
        return job

    def test_outcomes(self):
        self.job_with_intent("done", "claim")
        self.job_with_intent("notdone", "publish")
        self.job_with_intent("unknown", "merge")
        self.job_with_intent("raises", "close")
        self.job_with_intent("garbage", "close")
        self.store.create("idle", "idle")
        seen = []

        def reconcile(job, intent):
            seen.append(job.id)
            if job.id == "raises":
                raise TimeoutError("forge slow")
            return {"done": "done", "notdone": "not-done", "unknown": "unknown", "garbage": "yes"}[job.id]

        report = recover(self.store, reconcile)
        self.assertNotIn("idle", seen)
        self.assertEqual(report.done, ["done"])
        self.assertEqual(report.not_done, ["notdone"])
        self.assertEqual(sorted(report.parked), ["garbage", "raises", "unknown"])

        done = self.store.load("done")
        self.assertIsNone(done.intent)
        self.assertEqual(done.stage, "fix")
        notdone = self.store.load("notdone")
        self.assertIsNone(notdone.intent)
        self.assertEqual(notdone.stage, "claim")
        self.assertIsNone(notdone.parked)
        for job_id in ("unknown", "raises", "garbage"):
            j = self.store.load(job_id)
            self.assertIsNotNone(j.intent, job_id)  # kept so the next recovery checks again
            self.assertEqual(j.parked.kind, "auto")
        self.assertIn("forge slow", self.store.load("raises").parked.reason)

    def test_unknown_then_resolved_unparks(self):
        self.job_with_intent("j", "claim")
        recover(self.store, lambda j, i: "unknown")
        self.assertIsNotNone(self.store.load("j").parked)
        report = recover(self.store, lambda j, i: "done")
        self.assertEqual(report.done, ["j"])
        j = self.store.load("j")
        self.assertIsNone(j.parked)
        self.assertEqual(j.stage, "fix")

    def test_human_park_is_kept(self):
        job = self.job_with_intent("j", "claim")
        self.store.park(job, "stopped by operator", "human")
        recover(self.store, lambda j, i: "unknown")
        self.assertEqual(self.store.load("j").parked.kind, "human")
        recover(self.store, lambda j, i: "not-done")
        j = self.store.load("j")
        self.assertIsNone(j.intent)
        self.assertEqual(j.parked.reason, "stopped by operator")

    def test_done_with_unknown_op_needs_a_person(self):
        self.job_with_intent("j", "frobnicate")
        report = recover(self.store, lambda j, i: "done")
        self.assertEqual(report.parked, ["j"])
        self.assertEqual(self.store.load("j").parked.kind, "human")

    def test_next_arg_and_comment_advance(self):
        job = self.store.create("a", "a")
        self.store.begin_intent(job, "mark-ready", {"next": "merge"})
        job = self.store.create("b", "b")
        self.store.begin_intent(job, "comment", {"ref": "5"})
        job = self.store.create("c", "c")
        self.store.begin_intent(job, "claim", {"next": "not-a-stage"})
        report = recover(self.store, lambda j, i: "done")
        self.assertEqual(sorted(report.done), ["a", "b", "c"])
        self.assertEqual([self.store.load(x).stage for x in "abc"], ["merge", "waiting", "fix"])
        self.assertIsNone(self.store.load("b").parked)

    def test_unreadable_reported(self):
        self.store.ensure()
        (self.store.jobs_dir / "bad.json").write_text("{", encoding="utf-8")
        report = recover(self.store, lambda j, i: "done")
        self.assertEqual(report.unreadable, ["bad"])
        self.assertFalse(report.clean)


if __name__ == "__main__":
    unittest.main()
