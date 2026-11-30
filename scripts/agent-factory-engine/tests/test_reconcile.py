import tempfile
import unittest
from pathlib import Path

from af_engine.forge import RAISE, FakeForge, op_marker
from af_engine.reconcile import DONE, NOT_DONE, UNKNOWN, make_reconcile, reconcile
from af_engine.recovery import recover
from af_engine.state import StateStore
from forge_conformance import H1, H2


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self._tmp.name))
        self.f = FakeForge()
        self.item = self.f.add_item("x", ("af",))
        self.job = self.store.create("j", self.item)

    def tearDown(self):
        self._tmp.cleanup()

    def check(self, op, args=None, **job_fields):
        for k, v in job_fields.items():
            setattr(self.job, k, v)
        self.job.intent = None  # each check is a fresh crash-time intent
        intent = self.store.begin_intent(self.job, op, args or {})
        return reconcile(self.f, self.job, intent)

    def change(self, draft=True):
        self.f.push("af/1", H1)
        _, ref = self.f.open_change("af/1", "main", "t", "b", draft=draft)
        return ref

    def test_claim_and_release(self):
        self.assertEqual(self.check("claim"), NOT_DONE)
        self.assertEqual(self.check("release"), DONE)
        self.f.claim(self.item, "af-bot", "op")
        self.assertEqual(self.check("claim"), DONE)
        self.assertEqual(self.check("release"), NOT_DONE)
        self.f.drop_claim(self.item)
        self.f.seize(self.item, "rival")
        self.assertEqual(self.check("claim"), NOT_DONE)

    def test_publish(self):
        self.assertEqual(self.check("publish", branch="af/1"), NOT_DONE)
        self.change()
        self.assertEqual(self.check("publish", branch="af/1"), DONE)
        self.assertEqual(self.check("publish", branch=None), UNKNOWN)
        # A re-publish records the new head; done only once the open change is at it.
        self.assertEqual(self.check("publish", {"branch": "af/1", "head": H1}), DONE)
        self.assertEqual(self.check("publish", {"branch": "af/1", "head": H2}), NOT_DONE)

    def test_mark_ready(self):
        ref = self.change()
        self.assertEqual(self.check("mark-ready", change=int(ref)), NOT_DONE)
        self.f.mark_ready(ref, H1)
        self.assertEqual(self.check("mark-ready", change=int(ref)), DONE)
        self.f.close_change(ref)
        self.assertEqual(self.check("mark-ready", change=int(ref)), UNKNOWN)

    def test_merge(self):
        ref = self.change(draft=False)
        self.assertEqual(self.check("merge", change=int(ref), head=H1), NOT_DONE)
        self.f.merge(ref, H1)
        self.assertEqual(self.check("merge", change=int(ref), head=H1), DONE)
        self.assertEqual(self.check("merge", change=int(ref), head=H2), UNKNOWN)  # merged, but not what we sent
        self.assertEqual(self.check("merge", {"head": H1}, change=None), UNKNOWN)

    def test_close(self):
        self.assertEqual(self.check("close"), NOT_DONE)
        self.f.close(self.item)
        self.assertEqual(self.check("close"), DONE)

    def test_comment_found_by_op_marker(self):
        intent = self.store.begin_intent(self.job, "comment", {"ref": self.item})
        self.assertEqual(reconcile(self.f, self.job, intent), NOT_DONE)
        self.f.post_as(self.item, "rival", op_marker(intent.id))
        self.assertEqual(reconcile(self.f, self.job, intent), NOT_DONE)  # not ours
        self.f.comment(self.item, f"note\n{op_marker(intent.id)}")
        self.assertEqual(reconcile(self.f, self.job, intent), DONE)

    def test_unreadable_or_unknown_op_is_unknown(self):
        self.f.inject("owner", RAISE)
        self.assertEqual(self.check("claim"), UNKNOWN)
        self.assertEqual(self.check("teleport"), UNKNOWN)
        self.assertEqual(self.check("comment"), UNKNOWN)  # no ref to look at

    def test_with_recovery(self):
        self.f.claim(self.item, "af-bot", "op")
        self.store.begin_intent(self.job, "claim", {})
        other = self.store.create("k", self.f.add_item("y"))
        self.store.begin_intent(other, "close", {})
        self.f.inject("item", RAISE)
        report = recover(self.store, make_reconcile(self.f))
        self.assertEqual(report.done, ["j"])
        self.assertEqual(report.parked, ["k"])
        self.assertEqual(self.f.ops().count("close"), 0)  # reconcile never writes


if __name__ == "__main__":
    unittest.main()
