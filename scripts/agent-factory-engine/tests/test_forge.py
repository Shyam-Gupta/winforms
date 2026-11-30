import datetime as dt
import unittest

from af_engine.forge import (
    APPLY_AMBIGUOUS, BODY_LIMIT, RAISE, Check, Comment, FakeForge, ForgeError, Outcome, cap_body, claim_marker,
    live_claims, op_marker, owner_from, release_marker,
)
from forge_conformance import H1, H2, ForgeConformance

T = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)


class FakeForgeConformance(ForgeConformance, unittest.TestCase):
    def make(self):
        forge = FakeForge()
        return forge, forge

    def body(self, ref):
        return self.forge.bodies[ref]


class FakeForgeFaults(unittest.TestCase):
    def setUp(self):
        self.f = FakeForge()
        self.item = self.f.add_item("x", ("af",))

    def test_read_fault_raises_then_clears(self):
        self.f.inject("items", RAISE)
        with self.assertRaises(ForgeError):
            self.f.items("af")
        self.assertEqual(len(self.f.items("af")), 1)

    def test_outcome_fault_changes_nothing(self):
        for outcome in (Outcome.CONFLICT, Outcome.REFUSED, Outcome.AMBIGUOUS):
            self.f.inject("claim", outcome)
            self.assertEqual(self.f.claim(self.item, "af-bot", "op"), outcome)
            self.assertIsNone(self.f.owner(self.item))

    def test_apply_then_ambiguous(self):
        self.f.inject("claim", APPLY_AMBIGUOUS)
        self.assertEqual(self.f.claim(self.item, "af-bot", "op"), Outcome.AMBIGUOUS)
        self.assertEqual(self.f.owner(self.item), "af-bot")
        self.f.push("af/1", H1)
        self.f.inject("open_change", APPLY_AMBIGUOUS)
        self.assertEqual(self.f.open_change("af/1", "main", "t", "b"), (Outcome.AMBIGUOUS, None))
        self.assertIsNotNone(self.f.find_change("af/1"))

    def test_write_fault_raise(self):
        self.f.inject("close", RAISE)
        with self.assertRaises(ForgeError):
            self.f.close(self.item)
        self.assertEqual(self.f.item(self.item).state, "open")

    def test_persistent_fault_and_call_log(self):
        self.f.inject("identity", RAISE, times=None)
        for _ in range(3):
            with self.assertRaises(ForgeError):
                self.f.identity()
        self.assertEqual(self.f.ops(), ["identity"] * 3)

    def test_atomic_claim_against_rival(self):
        self.f.seize(self.item, "rival")
        self.assertEqual(self.f.claim(self.item, "af-bot", "op"), Outcome.CONFLICT)
        self.f.drop_claim(self.item)
        self.assertEqual(self.f.claim(self.item, "af-bot", "op"), Outcome.OK)
        self.assertEqual(self.f.item(self.item).assignees, ("af-bot",))

    def test_changed_files_unknown_raises(self):
        self.f.push("af/1", H1)
        _, ref = self.f.open_change("af/1", "main", "t", "b")
        with self.assertRaises(ForgeError):
            self.f.changed_files(ref, H1)  # never an empty list for "unknown"

    def test_head_follows_push(self):
        self.f.push("af/1", H1)
        _, ref = self.f.open_change("af/1", "main", "t", "b")
        self.f.push("af/1", H2)
        self.assertEqual(self.f.change(ref).head, H2)


class MarkerTests(unittest.TestCase):
    def c(self, i, author, body):
        return Comment(i, author, T, body)

    def test_earliest_live_claim_wins(self):
        comments = [self.c(2, "bob", claim_marker("bob", "b1")), self.c(1, "amy", claim_marker("amy", "a1"))]
        self.assertEqual(owner_from(comments), "amy")
        comments.append(self.c(3, "amy", release_marker("amy", "a1")))
        self.assertEqual(owner_from(comments), "bob")

    def test_markers_count_only_from_their_holder(self):
        comments = [self.c(1, "mallory", claim_marker("amy", "x")),
                    self.c(2, "amy", claim_marker("amy", "a")),
                    self.c(3, "mallory", release_marker("amy", "a"))]
        self.assertEqual([m.holder for m in live_claims(comments)], ["amy"])

    def test_plain_text_is_ignored(self):
        comments = [self.c(1, "amy", "claim holder=amy op=1 please"), self.c(2, "amy", "`<!-- af-engine:claim -->`")]
        self.assertIsNone(owner_from(comments))

    def test_release_cancels_only_earlier_claims(self):
        comments = [self.c(1, "amy", release_marker("amy", "r")), self.c(2, "amy", claim_marker("amy", "a"))]
        self.assertEqual(owner_from(comments), "amy")

    def test_login_case_and_bots(self):
        comments = [self.c(1, "AF-Bot[bot]", claim_marker("af-bot[bot]", "a"))]
        self.assertEqual(owner_from(comments), "AF-Bot[bot]")

    def test_bad_op_ids(self):
        for bad in ("", "a b", "x" * 65, "-->", None):
            with self.assertRaises(ValueError):
                op_marker(bad)

    def test_cap_body(self):
        self.assertEqual(cap_body("short"), "short")
        capped = cap_body("y" * (BODY_LIMIT * 2))
        self.assertEqual(len(capped), BODY_LIMIT)
        self.assertTrue(capped.endswith("_(truncated by af-engine)_"))

    def test_check_states(self):
        self.assertTrue(Check("a", "completed", "skipped", H1).passed)
        self.assertTrue(Check("a", "completed", "weird", H1).failed)
        self.assertTrue(Check("a", "completed", None, H1).failed)
        pending = Check("a", "queued", None, H1)
        self.assertFalse(pending.passed or pending.failed)


if __name__ == "__main__":
    unittest.main()
