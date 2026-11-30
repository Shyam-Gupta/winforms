import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from af_engine import state
from af_engine.state import StateError, StateStore, Unreadable


def fixed_clock():
    return datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class StateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = StateStore(self.root, clock=fixed_clock)

    def tearDown(self):
        self._tmp.cleanup()

    def test_round_trip_and_format(self):
        job = self.store.create("issue-42", "42")
        job.branch = "factory/42"
        job.change = 7
        job.extra["future_field"] = {"x": 1}
        self.store.save(job)
        rec = json.loads((self.root / ".factory" / "jobs" / "issue-42.json").read_text(encoding="utf-8"))
        self.assertEqual(rec["version"], 1)
        self.assertEqual(rec["created"], "2026-01-02T03:04:05Z")
        self.assertIsNone(rec["parked"])
        self.assertIsNone(rec["intent"])
        self.assertEqual(rec["future_field"], {"x": 1})
        loaded = self.store.load("issue-42")
        self.assertEqual(loaded, job)

    def test_crash_before_replace_keeps_old_record(self):
        job = self.store.create("j1", "1")
        before = self.store.path("j1").read_bytes()
        job.stage = "fix"
        with mock.patch.object(state.os, "replace", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.store.save(job)
        self.assertEqual(self.store.path("j1").read_bytes(), before)
        self.assertEqual(self.store.load("j1").stage, "claim")
        # A temp file left by a hard crash is ignored, not treated as a job.
        (self.store.jobs_dir / ".j1.json.999.deadbeef.tmp").write_bytes(b'{"half')
        self.assertEqual([j.id for j in self.store.load_all()], ["j1"])
        self.assertFalse(self.store.blocks_new_work())

    def test_fsync_called_before_replace(self):
        calls = []
        real_fsync, real_replace = os.fsync, os.replace
        with mock.patch.object(state.os, "fsync", side_effect=lambda fd: (calls.append("fsync"), real_fsync(fd))), \
             mock.patch.object(state.os, "replace", side_effect=lambda a, b: (calls.append("replace"), real_replace(a, b))):
            self.store.create("j1", "1")
        self.assertEqual(calls[:2], ["fsync", "replace"])

    def test_corrupt_record_blocks_new_work(self):
        self.store.create("good", "1")
        self.store.ensure()
        cases = {
            "trunc": b'{"version": 1, "id": "tr',
            "newer": json.dumps({"version": 2, "id": "newer"}).encode(),
            "badtype": json.dumps({"version": 1, "id": "badtype", "item": 5, "stage": "x",
                                   "created": "t", "updated": "t"}).encode(),
            "wrongid": self.store.path("good").read_bytes(),
        }
        for name, data in cases.items():
            (self.store.jobs_dir / f"{name}.json").write_bytes(data)
        jobs = self.store.load_all()
        unreadable = sorted(j.id for j in jobs if isinstance(j, Unreadable))
        self.assertEqual(unreadable, sorted(cases))
        self.assertTrue(self.store.blocks_new_work())
        with self.assertRaisesRegex(StateError, "unreadable"):
            self.store.load("trunc")

    def test_intent_lifecycle(self):
        job = self.store.create("j1", "1")
        intent = self.store.begin_intent(job, "claim", {"item": "1"})
        persisted = self.store.load("j1").intent
        self.assertEqual(persisted, intent)
        with self.assertRaisesRegex(StateError, "already has pending intent"):
            self.store.begin_intent(job, "publish")
        self.store.finish_intent(job, "done")
        self.assertIsNone(self.store.load("j1").intent)
        with self.assertRaises(StateError):
            self.store.finish_intent(job, "done")
        events = [json.loads(l)["event"] for l in self.store.log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(events, ["job.created", "intent.begin", "intent.finish"])

    def test_begin_intent_not_recorded_in_memory_when_save_fails(self):
        job = self.store.create("j1", "1")
        with mock.patch.object(self.store, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.begin_intent(job, "claim")
        self.assertIsNone(job.intent)

    def test_invalid_ids_and_duplicates(self):
        for bad in ("", "../x", "a/b", ".hidden"):
            with self.subTest(bad=bad), self.assertRaises(StateError):
                self.store.create(bad, "1")
        self.store.create("j1", "1")
        with self.assertRaisesRegex(StateError, "already exists"):
            self.store.create("j1", "1")

    def test_park_and_unpark(self):
        job = self.store.create("j1", "1")
        self.store.park(job, "forge down", "auto", retry_at="2026-01-02T04:00:00Z")
        p = self.store.load("j1").parked
        self.assertEqual((p.reason, p.kind, p.retry_at), ("forge down", "auto", "2026-01-02T04:00:00Z"))
        with self.assertRaises(StateError):
            self.store.park(job, "x", "maybe")
        self.store.unpark(job, "test")
        self.assertIsNone(self.store.load("j1").parked)


if __name__ == "__main__":
    unittest.main()
