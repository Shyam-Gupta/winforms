import dataclasses
import unittest

from af_engine.forge import Change, Check
from af_engine.gate import (
    HOLD, MERGE, READY, REFUSE, REPAIR, REVIEW, WAIT, Decision, Facts, ReviewFacts, UsageFacts, decide,
    human_paths_touched, matches,
)

H, OLD = "a" * 40, "b" * 40
CH = Change(ref="7", head=H, base="main", branch="af/1", draft=False, state="open", author="af-bot", mergeable=True)
APPROVE = ReviewFacts("approve", H, "claude-sonnet-5.5", "gpt-6.1-sol")
USAGE = UsageFacts(12.0, True, True)
GREEN = [Check("build", "completed", "success", H)]


def facts(**kw):
    base = dict(level="merge-within-policy", merge_strategy="direct", change=CH, head=H,
                files=[("src/a.cs", 10, 2)], local_checks=[("build", True, H), ("test", True, H)],
                forge_checks=GREEN, review=APPROVE, usage=USAGE, repair_round=0, repair_limit=2)
    base.update(kw)
    return Facts(**base)


def review(**kw):
    return dataclasses.replace(APPROVE, **kw)


def change(**kw):
    return dataclasses.replace(CH, **kw)


MANY = [(f"src/f{i}.cs", 1, 1) for i in range(6)]
BIG = [("src/a.cs", 150, 60)]

CASES = [
    # name, overrides, action
    ("all good merges", {}, MERGE),
    ("low risk small merges", {"level": "merge-low-risk"}, MERGE),
    ("low risk too many files", {"level": "merge-low-risk", "files": MANY}, READY),
    ("low risk too many lines", {"level": "merge-low-risk", "files": BIG}, READY),
    ("within policy ignores size", {"files": MANY + BIG}, MERGE),
    ("propose stops at ready", {"level": "propose"}, READY),
    ("observe stops at ready", {"level": "observe"}, READY),
    ("propose-only strategy", {"merge_strategy": "propose-only"}, READY),
    ("mergeable unknown", {"change": change(mergeable=None)}, READY),
    ("mergeable false repairs", {"change": change(mergeable=False)}, REPAIR),
    ("mergeable false at limit", {"change": change(mergeable=False), "repair_round": 2}, HOLD),
    # F3 / config
    ("policy from head", {"policy_source": "head"}, REFUSE),
    ("unknown level", {"level": "yolo"}, REFUSE),
    ("unknown strategy", {"merge_strategy": "force"}, REFUSE),
    # unreadable inputs
    ("change unreadable", {"change": None}, REFUSE),
    ("change closed", {"change": change(state="closed")}, REFUSE),
    ("change merged", {"change": change(state="merged")}, REFUSE),
    ("head unknown", {"head": None}, REFUSE),
    ("someone else pushed", {"change": change(head=OLD)}, HOLD),
    ("files unreadable", {"files": None}, REFUSE),
    ("usage missing", {"usage": None}, HOLD),
    ("usage unreadable", {"usage": UsageFacts(None, True, False)}, HOLD),
    ("usage over cap", {"usage": UsageFacts(99.0, False, True)}, HOLD),
    # F4
    ("workflow touched", {"files": [("src/a.cs", 1, 1), (".github/workflows/ci.yml", 1, 0)]}, HOLD),
    ("public api touched", {"files": [("src/System.Windows.Forms/PublicAPI.Unshipped.txt", 1, 0)]}, HOLD),
    ("props touched", {"files": [("Directory.Build.props", 1, 0)]}, HOLD),
    ("engine touched", {"files": [("scripts/agent-factory-engine/af_engine/gate.py", 1, 0)]}, HOLD),
    ("config extra path", {"files": [("src/secret/x.cs", 1, 0)], "human_review_paths": ("src/secret/**",)}, HOLD),
    ("human path beats ready", {"level": "propose", "files": [("eng/Versions.props", 1, 0)]}, HOLD),
    # checks
    ("local not run", {"local_checks": None}, WAIT),
    ("no local checks defined", {"local_checks": []}, REFUSE),
    ("local stale", {"local_checks": [("build", True, OLD)]}, WAIT),
    ("local failed", {"local_checks": [("build", False, H)]}, REPAIR),
    ("local failed at limit", {"local_checks": [("build", False, H)], "repair_round": 2}, HOLD),
    ("forge unreadable", {"forge_checks": None}, WAIT),
    ("forge pending", {"forge_checks": [Check("ci", "in_progress", None, H)]}, WAIT),
    ("forge queued", {"forge_checks": [Check("ci", "queued", None, H)]}, WAIT),
    ("forge failed", {"forge_checks": [Check("ci", "completed", "failure", H)]}, REPAIR),
    ("forge odd conclusion", {"forge_checks": [Check("ci", "completed", "mystery", H)]}, REPAIR),
    ("forge failure beats pending", {"forge_checks": [Check("a", "queued", None, H),
                                                      Check("b", "completed", "timed_out", H)]}, REPAIR),
    ("old-head forge failure ignored", {"forge_checks": [*GREEN, Check("ci", "completed", "failure", OLD)]}, MERGE),
    ("no forge checks at all", {"forge_checks": []}, MERGE),
    # review
    ("no review", {"review": None}, REVIEW),
    ("review of old head", {"review": review(head=OLD)}, REVIEW),
    ("request changes", {"review": review(verdict="request-changes")}, REPAIR),
    ("request changes at limit", {"review": review(verdict="request-changes"), "repair_round": 2}, HOLD),
    ("needs human", {"review": review(verdict="needs-human")}, HOLD),
    ("needs human for old head is final", {"review": review(verdict="needs-human", head=OLD)}, HOLD),
    ("needs human even with unreadable change", {"review": review(verdict="needs-human"), "change": None}, HOLD),
    ("unknown verdict", {"review": review(verdict="lgtm")}, REFUSE),
    ("same model", {"review": review(reviewer_model="Claude-Sonnet-5.5")}, HOLD),
    ("author model unknown", {"review": review(author_model=None)}, HOLD),
    ("reviewer model unknown", {"review": review(reviewer_model="")}, HOLD),
    ("failed checks before review", {"review": None, "local_checks": [("build", False, H)]}, REPAIR),
    ("pending checks before review", {"review": None, "forge_checks": [Check("ci", "queued", None, H)]}, WAIT),
]


class GateTable(unittest.TestCase):
    def test_table(self):
        for name, overrides, action in CASES:
            with self.subTest(name):
                d = decide(facts(**overrides))
                self.assertIsInstance(d, Decision)
                self.assertEqual(d.action, action, d.reason)
                self.assertTrue(d.reason)
                self.assertEqual(d.dry_run, overrides.get("level") == "observe")

    def test_observe_marks_every_decision_dry_run(self):
        for name, overrides, _ in CASES:
            if "level" in overrides:
                continue
            with self.subTest(name):
                d = decide(facts(level="observe", **overrides))
                self.assertTrue(d.dry_run)
                self.assertNotEqual(d.action, MERGE)

    def test_missing_info_never_helps(self):
        """Replacing any fact with None never yields a merge, nor lets a held or refused change become ready."""
        nullable = ("change", "head", "files", "local_checks", "forge_checks", "review", "usage")
        for name, overrides, _ in CASES:
            before = decide(facts(**overrides)).action
            for key in nullable:
                with self.subTest(name, missing=key):
                    after = decide(facts(**{**overrides, key: None})).action
                    self.assertNotEqual(after, MERGE)
                    if before in (HOLD, REFUSE):
                        self.assertNotEqual(after, READY)

    def test_repair_limit_boundary(self):
        bad = [("build", False, H)]
        self.assertEqual(decide(facts(local_checks=bad, repair_round=1)).action, REPAIR)
        held = decide(facts(local_checks=bad, repair_round=2))
        self.assertEqual(held.action, HOLD)
        self.assertEqual(held.details["failed"], ["build"])
        self.assertEqual(decide(facts(local_checks=bad, repair_limit=0)).action, HOLD)

    def test_details_explain(self):
        d = decide(facts(files=[(".github/x.yml", 1, 0), ("src/a.cs", 1, 0)]))
        self.assertEqual(d.details["paths"], [".github/x.yml"])
        d = decide(facts())
        self.assertEqual(d.details["head"], H)
        self.assertEqual((d.details["files"], d.details["lines"]), (1, 12))

    def test_pure(self):
        f = facts()
        self.assertEqual(decide(f), decide(f))


class PathMatching(unittest.TestCase):
    def test_globs(self):
        table = [
            ("eng/**", "eng/Versions.props", True),
            ("eng/**", "eng/common/x/y.ps1", True),
            ("eng/**", "src/eng/x", False),
            ("eng/**", "engine/x", False),
            ("**/*.props", "Directory.Build.props", True),
            ("**/*.props", "src/a/b/x.props", True),
            ("**/*.props", "src/x.props.cs", False),
            ("**/PublicAPI.*.txt", "src/S/PublicAPI.Shipped.txt", True),
            ("azure-pipelines*.yml", "azure-pipelines-pr.yml", True),
            ("azure-pipelines*.yml", "eng/azure-pipelines.yml", False),
            ("global.json", "global.json", True),
            ("global.json", "src/global.json", False),
            ("docs/f?.md", "docs/f1.md", True),
            ("docs/f?.md", "docs/f/.md", False),
            ("src/*.cs", "src/a/b.cs", False),
            (".github/**", ".GitHub/workflows/ci.yml", True),
            (".github/**", ".\\.github\\workflows\\ci.yml", True),
            (".github/**", "/.github/x", True),
            ("a+b/**", "a+b/c", True),
            ("a+b/**", "aab/c", False),
        ]
        for pattern, path, want in table:
            with self.subTest(pattern=pattern, path=path):
                self.assertEqual(matches(path, pattern), want)

    def test_touched_sorted_unique(self):
        files = [("eng/b", 1, 0), ("eng/a", 1, 0), ("eng/a", 0, 0), ("src/c", 1, 0)]
        self.assertEqual(human_paths_touched(files, ("eng/**",)), ["eng/a", "eng/b"])


if __name__ == "__main__":
    unittest.main()
