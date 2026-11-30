"""Shared `EngineForge` conformance cases, run against every forge implementation.

A test class mixes in `ForgeConformance` with `unittest.TestCase` and provides
`make()` returning `(forge, world)`: `world` simulates the rest of the world
(add_item, push, move_head, seize, merge_externally, set_files, set_checks,
protect) and `body(ref)` returns a change's stored body.
"""

from __future__ import annotations

import datetime as dt

from af_engine.forge import BODY_LIMIT, Check, ForgeError, Outcome

H1, H2, H3 = "1" * 40, "2" * 40, "3" * 40
T0 = dt.datetime(2025, 6, 1, tzinfo=dt.timezone.utc)


class ForgeConformance:
    def make(self):
        raise NotImplementedError

    def setUp(self):
        self.forge, self.world = self.make()
        self.me = self.forge.identity()

    def opened(self, branch="af/1", head=H1, draft=True):
        self.world.push(branch, head)
        outcome, ref = self.forge.open_change(branch, "main", "Fix it", "body", draft=draft)
        self.assertEqual(outcome, Outcome.OK)
        return ref

    # Reads

    def test_identity_is_stable(self):
        self.assertTrue(self.me)
        self.assertEqual(self.forge.identity(), self.me)

    def test_capabilities_is_frozenset(self):
        self.assertIsInstance(self.forge.capabilities(), frozenset)

    def test_items_oldest_first_by_label_and_state(self):
        new = self.world.add_item("new", ("af",), created=T0 + dt.timedelta(days=2))
        old = self.world.add_item("old", ("af", "bug"), created=T0)
        self.world.add_item("other", ("bug",), created=T0)
        closed = self.world.add_item("done", ("af",), created=T0, state="closed")
        self.assertEqual([i.ref for i in self.forge.items("af")], [old, new])
        self.assertEqual([i.ref for i in self.forge.items("af", "closed")], [closed])
        got = self.forge.item(old)
        self.assertEqual((got.title, got.state, got.created), ("old", "open", T0))
        self.assertEqual(got.labels, frozenset({"af", "bug"}))

    def test_items_exclude_changes(self):
        self.opened()
        self.assertEqual(self.forge.items("af"), [])

    def test_unknown_item_raises(self):
        with self.assertRaises(ForgeError):
            self.forge.item("999")

    # Claims

    def test_claim_release_cycle(self):
        ref = self.world.add_item("x", ("af",))
        self.assertIsNone(self.forge.owner(ref))
        self.assertEqual(self.forge.claim(ref, self.me, "op-1"), Outcome.OK)
        self.assertEqual(self.forge.owner(ref).casefold(), self.me.casefold())
        self.assertEqual(self.forge.claim(ref, self.me, "op-2"), Outcome.OK)  # already ours
        self.assertEqual(self.forge.release(ref, self.me, "op-3"), Outcome.OK)
        self.assertIsNone(self.forge.owner(ref))
        self.assertEqual(self.forge.release(ref, self.me, "op-4"), Outcome.OK)  # repeat is safe
        self.assertEqual(self.forge.claim(ref, self.me, "op-5"), Outcome.OK)
        self.assertEqual(self.forge.owner(ref).casefold(), self.me.casefold())

    def test_claim_held_by_another_conflicts(self):
        ref = self.world.add_item("x", ("af",))
        self.world.seize(ref, "rival")
        self.assertEqual(self.forge.claim(ref, self.me, "op-1"), Outcome.CONFLICT)
        self.assertEqual(self.forge.owner(ref), "rival")
        self.assertEqual(self.forge.release(ref, self.me, "op-2"), Outcome.OK)
        self.assertEqual(self.forge.owner(ref), "rival")  # releasing never frees another's claim

    def test_claim_rejects_bad_op_id(self):
        ref = self.world.add_item("x", ("af",))
        with self.assertRaises(ValueError):
            self.forge.claim(ref, self.me, "bad id with spaces")

    # Changes

    def test_open_change_is_idempotent(self):
        ref = self.opened()
        self.assertEqual(self.forge.open_change("af/1", "main", "Fix it", "body"), (Outcome.OK, ref))
        ch = self.forge.change(ref)
        self.assertEqual((ch.head, ch.base, ch.branch, ch.draft, ch.state), (H1, "main", "af/1", True, "open"))
        self.assertEqual(self.forge.find_change("af/1").ref, ref)
        self.assertIsNone(self.forge.find_change("af/none"))

    def test_open_change_without_branch_refused(self):
        outcome, ref = self.forge.open_change("af/unpushed", "main", "t", "b")
        self.assertEqual((outcome, ref), (Outcome.REFUSED, None))

    def test_open_change_caps_body(self):
        self.world.push("af/big", H1)
        outcome, ref = self.forge.open_change("af/big", "main", "t", "x" * (BODY_LIMIT + 5000), item=None)
        self.assertEqual(outcome, Outcome.OK)
        self.assertLessEqual(len(self.body(ref)), BODY_LIMIT)

    def test_unknown_change_raises(self):
        with self.assertRaises(ForgeError):
            self.forge.change("999")

    def test_changed_files_bound_to_head(self):
        ref = self.opened()
        self.world.set_files(ref, [("src/a.cs", 3, 1)])
        self.assertEqual(self.forge.changed_files(ref, H1), [("src/a.cs", 3, 1)])
        self.world.move_head(ref, H2)
        with self.assertRaises(ForgeError):
            self.forge.changed_files(ref, H1)

    def test_checks_for_head(self):
        self.world.set_checks(H1, [Check("build", "completed", "success", H1), Check("test", "in_progress", None, H1)])
        got = {c.name: c for c in self.forge.checks(H1)}
        self.assertTrue(got["build"].passed)
        self.assertFalse(got["test"].passed or got["test"].failed)
        self.assertEqual(self.forge.checks(H3), [])

    def test_comment_is_readable(self):
        ref = self.world.add_item("x")
        self.assertEqual(self.forge.comment(ref, "hello"), Outcome.OK)
        bodies = [c.body for c in self.forge.comments(ref)]
        self.assertIn("hello", bodies)

    def test_mark_ready(self):
        ref = self.opened()
        self.assertEqual(self.forge.mark_ready(ref, H2), Outcome.CONFLICT)
        self.assertTrue(self.forge.change(ref).draft)
        self.assertEqual(self.forge.mark_ready(ref, H1), Outcome.OK)
        self.assertFalse(self.forge.change(ref).draft)
        self.assertEqual(self.forge.mark_ready(ref, H1), Outcome.OK)

    def test_merge_exact_head(self):
        ref = self.opened(draft=False)
        self.assertEqual(self.forge.merge(ref, H2), Outcome.CONFLICT)
        self.assertEqual(self.forge.change(ref).state, "open")
        self.assertEqual(self.forge.merge(ref, H1), Outcome.OK)
        ch = self.forge.change(ref)
        self.assertEqual((ch.state, ch.merged_head), ("merged", H1))
        self.assertEqual(self.forge.merge(ref, H1), Outcome.OK)
        self.assertEqual(self.forge.merge(ref, H2), Outcome.CONFLICT)

    def test_merge_refused_by_forge(self):
        draft = self.opened("af/d", H1, draft=True)
        self.assertEqual(self.forge.merge(draft, H1), Outcome.REFUSED)
        protected = self.opened("af/p", H2, draft=False)
        self.world.protect(protected)
        self.assertEqual(self.forge.merge(protected, H2), Outcome.REFUSED)
        self.assertEqual(self.forge.change(protected).state, "open")
        self.assertEqual(self.forge.merge(protected, H2, method="octopus"), Outcome.REFUSED)

    def test_merged_elsewhere_at_other_head(self):
        ref = self.opened(draft=False)
        self.world.merge_externally(ref, H3)
        self.assertEqual(self.forge.merge(ref, H1), Outcome.CONFLICT)

    def test_close_is_idempotent(self):
        ref = self.world.add_item("x")
        self.assertEqual(self.forge.close(ref), Outcome.OK)
        self.assertEqual(self.forge.item(ref).state, "closed")
        self.assertEqual(self.forge.close(ref, "not_planned"), Outcome.OK)
        self.assertEqual(self.forge.close(ref, "bogus"), Outcome.REFUSED)
