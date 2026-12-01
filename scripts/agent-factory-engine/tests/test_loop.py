"""End-to-end loop tests: a temp git repo as controller, a local bare repo as the fork, FakeForge, scripted
sessions and checks. No network."""

import datetime as dt
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from af_engine import config as cfg
from af_engine import loop
from af_engine import session
from af_engine.cli import EXIT_OK, main
from af_engine.forge import FakeForge, Outcome
from af_engine.reconcile import make_reconcile
from af_engine.recovery import recover
from af_engine.state import StateStore

FORK_URL = "https://github.com/Shyam-Gupta/winforms"
AUTHOR_MODEL, REVIEWER_MODEL = "model-author", "model-reviewer"

ENGINE_TOML = """\
schema = 1
paused = {paused}
[forge]
url = "{url}"
remote = "fork"
[autonomy]
level = "{level}"
merge_strategy = "{strategy}"
[limits]
max_jobs = {max_jobs}
repair_rounds = 2
retry_minutes = 1
max_attempts = 3
[roles.author]
model = "{author}"
[roles.reviewer]
model = "{reviewer}"
[[checks]]
id = "unit"
run = ["fake-check"]
timeout = 60
"""


def toml(level="propose", strategy="propose-only", max_jobs=3, paused="false", author=AUTHOR_MODEL,
         reviewer=REVIEWER_MODEL):
    return ENGINE_TOML.format(level=level, strategy=strategy, max_jobs=max_jobs, paused=paused, url=FORK_URL,
                              author=author, reviewer=reviewer)


def git(cwd, *args):
    p = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=str(cwd),
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        raise AssertionError(f"git {args}: {p.stderr}")
    return p.stdout.strip()


def bare_git(bare, *args):
    return git(bare, f"--git-dir={bare}", *args)


class SimulatedCrash(BaseException):
    pass


class GitFakeForge(FakeForge):
    """FakeForge whose changed files come from the real commits in the controller repo."""

    def __init__(self, repo):
        super().__init__()
        self.repo = repo

    def changed_files(self, ref, head):
        ch = self._change(ref)
        if ch.head != head:
            return super().changed_files(ref, head)
        base = git(self.repo, "merge-base", "refs/remotes/fork/main", head)
        files = []
        for line in git(self.repo, "diff", "--numstat", base, head).splitlines():
            a, d, path = line.split("\t")
            files.append((path, int(a), int(d)))
        self.set_files(ref, files, head)
        return super().changed_files(ref, head)


class Publisher(loop.GitPublisher):
    """Real push to the bare fork, mirrored into FakeForge so its change follows the branch."""

    def __init__(self, forge, *a):
        super().__init__(*a)
        self.forge = forge
        self.pushes = []

    def push(self, branch, head, previous=None):
        super().push(branch, head, previous)
        self.pushes.append((branch, head))
        self.forge.push(branch, head)


class MirrorOnlyPublisher:
    """Publisher that skips the git push and only moves FakeForge's branch head."""

    def __init__(self, forge):
        self.forge = forge

    def verify(self):
        pass

    def push(self, branch, head, previous=None):
        self.forge.push(branch, head)


class ScriptedRunner(session.FakeRunner):
    """FakeRunner whose step results may be callables of the session's workdir (reviewers need the head)."""

    def __call__(self, argv, cwd, env, stdout=None, **kw):
        if self.steps and callable(self.steps[0].result):
            step = self.steps[0]
            self.steps[0] = session.FakeStep(step.result(cwd), step.usage, step.commits, step.exit_code, step.hang)
        return super().__call__(argv, cwd, env, stdout=stdout, **kw)


def author(path="src/fix.txt", content="fixed\n", status="done"):
    return session.FakeStep(result={"summary": "fixed it", "tests": ["unit"], "status": status, "notes": ""},
                            usage=session.fake_usage(1.0, (AUTHOR_MODEL,)),
                            commits=[(path, content, "fix")] if status == "done" else ())


def reviewer(verdict="approve", findings=()):
    def result(cwd):
        head = git(cwd, "rev-parse", "HEAD")
        return {"verdict": verdict, "head": head, "findings": list(findings)}

    return session.FakeStep(result=result, usage=session.fake_usage(0.5, (REVIEWER_MODEL,)))


class LoopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.root, self.bare = tmp / "repo", tmp / "fork.git"
        self.root.mkdir()
        git(tmp, "init", "-q", "--bare", "-b", "main", str(self.bare))
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "core.autocrlf", "false")
        (self.root / ".gitignore").write_text(".factory/\n", encoding="utf-8")
        (self.root / "README.md").write_text("hello\n", encoding="utf-8")
        self.write_toml(toml())
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "base")
        git(self.root, "remote", "add", "fork", str(self.bare))
        git(self.root, "push", "-q", "fork", "main")
        self.base = git(self.root, "rev-parse", "HEAD")
        self.forge = GitFakeForge(self.root)
        self.runner = ScriptedRunner([])
        self.check_codes = []
        self.check_heads = []
        self.test_codes, self.test_runs = [], []
        self.crash_at = None
        self.crash_points = set()
        self.policy = None
        self.cycle_budget = None
        self.now = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
        self.store = StateStore(self.root, clock=lambda: self.now)
        self.publisher = Publisher(self.forge, self.root, "fork", str(self.bare))
        self.deps = loop.Deps(forge=self.forge, session_runner=self.runner, check_runner=self.check,
                              remote_url=str(self.bare), work_root=tmp / "work", env_source={"PATH": ""},
                              publisher=self.publisher, crash=self.crash, sleep=lambda s: None)

    def tearDown(self):
        subprocess.run(["git", "worktree", "prune"], cwd=str(self.root), capture_output=True)
        self._tmp.cleanup()

    def write_toml(self, text):
        (self.root / ".agent-factory").mkdir(exist_ok=True)
        (self.root / ".agent-factory" / "engine.toml").write_text(text, encoding="utf-8")

    def commit_base_toml(self, text):
        self.write_toml(text)
        git(self.root, "commit", "-q", "-am", "policy")
        git(self.root, "push", "-q", "fork", "main")

    def check(self, argv, cwd, env, stdout=None, **kw):
        if "--project" in argv:
            self.test_runs.append(argv)
            code = self.test_codes.pop(0) if self.test_codes else 0
            if code:
                stdout.write(b"  Failed Fix.Tests.Value [1 ms]\n  Assert.Equal() Failure: expected 1")
            return session._FakeProc(code, False)
        code = self.check_codes.pop(0) if self.check_codes else 0
        self.check_heads.append(git(cwd, "rev-parse", "HEAD"))
        return session._FakeProc(code, False)

    def crash(self, point, op):
        if self.crash_at == (point, op):
            self.crash_at = None
            raise SimulatedCrash(f"{point} {op}")
        if (point, op) in self.crash_points:
            self.crash_points.discard((point, op))
            raise SimulatedCrash(f"{point} {op}")

    def cycle(self):
        if self.cycle_budget is not None:
            self.cycle_budget -= 1
            if self.cycle_budget < 0:
                self.fail("cycle budget exhausted: the loop is not converging")
        recover(self.store, make_reconcile(self.forge))
        return loop.run_cycle(self.root, self.store, cfg.load(self.root), self.deps, policy=self.policy)

    def job(self, ref="1"):
        return self.store.load(f"issue-{ref}")

    def run_until(self, stage, ref="1", limit=30, parked=False):
        for _ in range(limit):
            try:
                self.cycle()
            except SimulatedCrash:
                continue
            j = self.job(ref) if (self.store.jobs_dir / f"issue-{ref}.json").exists() else None
            if j is not None and j.stage == stage and (j.parked is not None) == parked and j.intent is None:
                return j
        self.fail(f"job never reached {stage} (parked={parked}): {self.job(ref)}")

    def writes(self, op):
        return self.forge.ops().count(op)

    # Happy path and gate outcomes

    def test_happy_path_to_ready_then_merged_by_person(self):
        ref = self.forge.add_item("Fix the thing", labels=("factory-ready",), body="please")
        self.runner.steps += [author(), reviewer()]
        j = self.run_until("waiting", ref)
        ch = self.forge.change(str(j.change))
        self.assertFalse(ch.draft)
        self.assertEqual(ch.head, j.head)
        self.assertEqual(self.forge.owner(ref), self.forge.login)
        self.assertEqual(bare_git(self.bare, "rev-parse", f"refs/heads/factory/issue-{ref}"), j.head)
        comments = [c.body for c in self.forge.comments(str(j.change))]
        self.assertEqual(len(comments), 1)
        self.assertIn("ready for review", comments[0])
        self.assertIn("af-engine:op", comments[0])
        self.assertEqual(j.extra["review"]["model"], REVIEWER_MODEL)
        self.assertEqual(len(self.runner.calls), 2)  # one author, one reviewer
        self.assertNotIn("merge", self.forge.ops())
        for op in ("claim", "open_change", "mark_ready", "comment"):
            self.assertEqual(self.writes(op), 1, op)
        reviewer_call = self.runner.calls[1]
        self.assertIn(f"review-{j.head[:12]}", reviewer_call["cwd"])
        self.assertIn(f"--model={REVIEWER_MODEL}", " ".join(reviewer_call["argv"]).replace("--model ", "--model="))

        self.cycle()
        self.assertEqual(self.job(ref).stage, "waiting")  # a person has not merged yet
        self.forge.merge_externally(str(j.change))
        j = self.run_until("done", ref)
        self.assertEqual(self.forge.item(ref).state, "closed")
        self.assertIsNone(self.forge.owner(ref))
        self.assertTrue(j.extra.get("cleaned"))
        self.assertFalse((self.deps.work_root / j.id).exists())

    def test_repair_round_then_ready(self):
        ref = self.forge.add_item("x", labels=("factory-ready",))
        finding = {"path": "src/fix.txt", "line": 1, "severity": "major", "body": "wrong value"}
        self.runner.steps += [author(), reviewer("request-changes", [finding]),
                              author(content="fixed better\n"), reviewer()]
        j = self.run_until("waiting", ref)
        self.assertEqual(j.repair_round, 1)
        self.assertEqual(len(self.publisher.pushes), 2)
        self.assertEqual(bare_git(self.bare, "rev-parse", f"refs/heads/factory/issue-{ref}"), j.head)
        repair_prompt = self.runner.calls[2]["argv"]
        self.assertIn("wrong value", " ".join(repair_prompt))
        self.assertIn("repair round 1", " ".join(repair_prompt))
        self.assertEqual(self.writes("open_change"), 2)  # idempotent re-open returns the same change
        self.assertEqual(len(self.forge.comments(str(j.change))), 1)

    def test_failed_checks_repair_then_hold_at_limit(self):
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.check_codes = [1, 1, 1]
        self.runner.steps += [author(), author(content="2\n"), author(content="3\n")]
        j = self.run_until("gate", ref, parked=True)
        self.assertEqual(j.repair_round, 2)
        self.assertEqual(j.parked.kind, "human")
        self.assertIn("repair limit", j.parked.reason)
        self.assertNotIn("mark_ready", self.forge.ops())

    def test_recheck_after_environment_failure_reruns_checks_at_same_head(self):
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.check_codes = [1]  # the environment is broken: checks fail whatever the author does
        nothing = session.FakeStep(result={"summary": "nothing to fix", "tests": [], "status": "done", "notes": ""},
                                   usage=session.fake_usage(1.0, (AUTHOR_MODEL,)))
        self.runner.steps += [author(), nothing, reviewer()]
        j = self.run_until("repair", ref, parked=True)
        self.assertIn("committed nothing new", j.parked.reason)
        self.assertEqual((j.repair_round, self.check_heads), (1, [j.head]))
        self.cycle()  # cached results would keep failing; the job stays held
        self.assertEqual(self.check_heads, [j.head])

        out = io.StringIO()
        code = main(["--root", str(self.root), "recheck", j.id, "--reset-repairs"], out=out,
                    deps_factory=lambda c: self.deps)
        self.assertEqual(code, EXIT_OK, out.getvalue())
        k = self.job(ref)
        self.assertEqual((k.stage, k.repair_round, k.parked), ("test", 0, None))
        self.assertNotIn("checks", k.extra)
        self.assertNotIn("decision", k.extra)

        k = self.run_until("waiting", ref)
        self.assertEqual(k.head, j.head)
        self.assertEqual(self.check_heads, [j.head, j.head])  # re-ran at the same head, not served from cache
        self.assertTrue(all(c["ok"] for c in k.extra["checks"]))
        self.assertEqual(k.repair_round, 0)
        self.assertEqual(len(self.runner.calls), 3)  # author, repair author, reviewer
        events = [json.loads(line)["event"] for line in self.store.log_path.read_text(encoding="utf-8").splitlines()]
        self.assertIn("job.recheck", events)

    def test_failing_targeted_tests_drive_repair(self):
        (self.root / ".dotnet").mkdir()
        (self.root / ".dotnet" / "dotnet.exe").write_bytes(b"")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "Fix.Tests.csproj").write_text("<Project />\n", encoding="utf-8")
        git(self.root, "add", "-A")
        self.commit_base_toml(toml() + '[tests]\nrequire_for = ["src/**"]\n[[test_targets]]\nid = "fix"\n'
                              'paths = ["src/**", "tests/**"]\nproject = "tests/Fix.Tests.csproj"\n')
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.test_codes = [1]
        self.runner.steps += [author(), author(content="fixed better\n"), reviewer()]
        j = self.run_until("waiting", ref)
        self.assertEqual(j.repair_round, 1)
        self.assertEqual(len(self.test_runs), 2)
        self.assertEqual(self.test_runs[0][1:5], ["test", "--project", os.path.join("tests", "Fix.Tests.csproj"),
                                                  "--no-build"])
        repair_prompt = " ".join(self.runner.calls[1]["argv"])
        self.assertIn("Check tests failed", repair_prompt)
        self.assertIn("Fix.Tests.csproj (exit code 1)", repair_prompt)
        self.assertIn("Assert.Equal() Failure: expected 1", repair_prompt)
        comment = self.forge.comments(str(j.change))[0].body
        self.assertIn("tests passed (passed: Fix.Tests.csproj)", comment)

    def test_tests_triage_policy_stricter_wins(self):
        targets = '[[test_targets]]\nid = "fix"\npaths = ["src/**"]\nproject = "tests/Fix.Tests.csproj"\n'
        self.commit_base_toml(toml() + '[tests]\nretry_failures = false\nmax_retry = 20\n' + targets)
        self.write_toml(toml() + '[tests]\nbaseline = false\nmax_retry = 5\n' + targets)
        p = loop.load_policy(self.root, cfg.load(self.root), self.deps.git, str(self.bare))
        self.assertEqual((p.tests.retry_failures, p.tests.baseline, p.tests.max_retry), (False, False, 5))
        self.write_toml(toml() + '[tests]\nmax_retry = 80\n' + targets)
        p = loop.load_policy(self.root, cfg.load(self.root), self.deps.git, str(self.bare))
        self.assertEqual((p.tests.retry_failures, p.tests.baseline, p.tests.max_retry), (False, True, 20))

    def test_needs_human_review_holds(self):
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.runner.steps += [author(), reviewer("needs-human")]
        j = self.run_until("gate", ref, parked=True)
        self.assertEqual(j.parked.kind, "human")
        self.assertIn("asked for a person", j.parked.reason)
        self.assertNotIn("mark_ready", self.forge.ops())
        self.cycle()  # a held job stays held
        self.assertEqual(self.job(ref).parked.kind, "human")

    def test_human_review_path_holds(self):
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.runner.steps += [author(path=".github/workflows/ci.yml")]
        j = self.run_until("gate", ref, parked=True)
        self.assertIn("F4", j.parked.reason)
        self.assertNotIn("mark_ready", self.forge.ops())

    def test_author_blocked_holds(self):
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.runner.steps += [author(status="blocked")]
        j = self.run_until("fix", ref, parked=True)
        self.assertEqual(j.parked.kind, "human")
        self.assertIn("author blocked", j.parked.reason)

    def test_failed_session_retries_with_backoff(self):
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.runner.steps += [session.FakeStep(exit_code=1, usage=session.fake_usage(0.2, (AUTHOR_MODEL,))), author(), reviewer()]
        j = self.run_until("fix", ref, parked=True)
        self.assertEqual((j.parked.kind, j.attempts), ("auto", 1))
        self.cycle()
        self.assertIsNotNone(self.job(ref).parked)  # not due yet
        self.now += dt.timedelta(minutes=2)
        self.run_until("waiting", ref)

    def test_same_model_for_reviewer_holds(self):
        # The config parser refuses equal models, so simulate a reviewer model that matches case-insensitively.
        self.commit_base_toml(toml(reviewer=AUTHOR_MODEL.upper()))
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.runner.steps += [author()]
        j = self.run_until("review", ref, parked=True)
        self.assertIn("F2", j.parked.reason)

    def test_merge_autonomy_merges_at_exact_head(self):
        self.commit_base_toml(toml(level="merge-within-policy", strategy="direct"))
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.runner.steps += [author(), reviewer()]
        j = self.run_until("done", ref)
        ch = self.forge.change(str(j.change))
        self.assertEqual((ch.state, ch.merged_head), ("merged", j.head))
        self.assertEqual(self.writes("merge"), 1)
        self.assertEqual(self.forge.item(ref).state, "closed")

    def test_closed_unmerged_releases_and_holds(self):
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.runner.steps += [author(), reviewer()]
        j = self.run_until("waiting", ref)
        self.forge.close_change(str(j.change))
        j = self.run_until("released", ref, parked=True)
        self.assertEqual(j.parked.kind, "human")
        self.assertIsNone(self.forge.owner(ref))
        self.assertEqual(self.forge.item(ref).state, "open")

    def test_held_job_still_observes_merge(self):
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.runner.steps += [author(path=".github/x.yml")]
        j = self.run_until("gate", ref, parked=True)
        self.forge.mark_ready(str(j.change), j.head)
        self.forge.merge_externally(str(j.change))
        self.run_until("done", ref)
        self.assertEqual(self.forge.item(ref).state, "closed")

    # Admission

    def test_intake_oldest_first_respects_max_jobs_and_labels(self):
        self.commit_base_toml(toml(max_jobs=2))
        a = self.forge.add_item("a", labels=("factory-ready",))
        held = self.forge.add_item("held", labels=("factory-ready", "factory-hold"))
        taken = self.forge.add_item("taken", labels=("factory-ready",))
        self.forge.seize(taken, "someone-else")
        self.forge.add_item("unlabelled")
        b = self.forge.add_item("b", labels=("factory-ready",))
        c = self.forge.add_item("c", labels=("factory-ready",))
        report = self.cycle()
        self.assertEqual(report.admitted, [f"issue-{a}", f"issue-{b}"])
        self.assertEqual(self.cycle().admitted, [])
        self.assertNotIn(held, [j.item for j in self.store.load_all()])
        self.assertNotIn(c, [j.item for j in self.store.load_all()])

    def test_max_jobs_lower_of_local_and_base(self):
        self.write_toml(toml(max_jobs=1))  # local only; base allows 3
        self.forge.add_item("a", labels=("factory-ready",))
        self.forge.add_item("b", labels=("factory-ready",))
        self.assertEqual(len(self.cycle().admitted), 1)

    def test_paused_admits_nothing_but_advances(self):
        ref = self.forge.add_item("a", labels=("factory-ready",))
        self.cycle()
        self.write_toml(toml(paused="true"))
        self.forge.add_item("b", labels=("factory-ready",))
        report = self.cycle()
        self.assertEqual(report.admitted, [])
        self.assertIn("paused", "\n".join(report.lines))
        self.assertEqual(self.job(ref).stage, "fix")  # the existing job still advanced

    def test_base_paused_or_halt_wins(self):
        self.commit_base_toml(toml(paused="true"))
        self.write_toml(toml())
        self.forge.add_item("a", labels=("factory-ready",))
        self.assertEqual(self.cycle().admitted, [])
        self.commit_base_toml(toml().replace("paused = false", "paused = false\nhalt = true"))
        self.write_toml(toml())
        report = self.cycle()
        self.assertIn("halt", report.lines[0])

    def test_observe_is_a_dry_run(self):
        ref = self.forge.add_item("a", labels=("factory-ready",))
        self.forge.add_item("b", labels=("factory-ready",))
        self.store.create(f"issue-{ref}", ref, "claim")
        before = {p.name: p.read_bytes() for p in self.store.jobs_dir.iterdir()}
        self.write_toml(toml(level="observe"))
        report = self.cycle()
        self.assertTrue(report.dry_run)
        text = "\n".join(report.lines)
        self.assertIn(f"would claim item #{ref}", text)
        self.assertIn("would admit item #", text)
        self.assertEqual(self.forge.calls, [c for c in self.forge.calls if c[0] not in loop_write_ops()])
        self.assertEqual({p.name: p.read_bytes() for p in self.store.jobs_dir.iterdir()}, before)
        self.assertEqual(self.runner.calls, [])

    def test_cli_cycle_uses_injected_deps(self):
        self.forge.add_item("a", labels=("factory-ready",))
        out = io.StringIO()
        code = main(["--root", str(self.root), "cycle"], out=out, deps_factory=lambda c: self.deps)
        self.assertEqual(code, EXIT_OK, out.getvalue())
        self.assertIn("cycle: 1 admitted", out.getvalue())

    # Publishing

    def test_push_refused_for_non_matching_remote(self):
        git(self.root, "remote", "set-url", "--push", "fork", "https://github.com/dotnet/winforms.git")
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.runner.steps += [author()]
        j = self.run_until("publish", ref, parked=True)
        self.assertEqual(j.parked.kind, "human")
        self.assertIn("push refused", j.parked.reason)
        self.assertNotIn("open_change", self.forge.ops())
        with self.assertRaises(AssertionError):
            bare_git(self.bare, "rev-parse", "--verify", f"refs/heads/factory/issue-{ref}")

    def test_publisher_refuses_foreign_branches(self):
        p = loop.GitPublisher(self.root, "fork", str(self.bare))
        for branch in ("main", "refs/heads/main", "factory/../main"):
            with self.subTest(branch=branch), self.assertRaises((loop.PublishRefused, Exception)):
                p.push(branch, self.base)
        self.assertEqual(bare_git(self.bare, "rev-parse", "main"), self.base)
        with self.assertRaises(loop.PublishRefused):
            loop.GitPublisher(self.root, "fork", FORK_URL).push("factory/x", self.base)

    def test_job_error_is_contained(self):
        ref = self.forge.add_item("x", labels=("factory-ready",))
        other = self.forge.add_item("y", labels=("factory-ready",))
        self.cycle()
        self.cycle()
        self.runner.steps += [author()]
        orig = self.forge.item
        self.forge.item = lambda r: (_ for _ in ()).throw(RuntimeError("boom")) if r == ref else orig(r)
        report = self.cycle()
        self.assertTrue(any("boom" in e for e in report.errors))
        self.assertEqual(self.job(ref).parked.kind, "auto")
        self.assertEqual([e for e in report.errors if f"issue-{other}" in e], [])
        self.assertEqual(self.job(other).stage, "publish")
        self.assertIsNone(self.job(other).parked)

    # Fault injection at each intent boundary

    def test_crash_at_every_intent_boundary_converges_without_duplicate_writes(self):
        # One lifecycle crashes once at every journaled write, at both boundaries: first after the intent is
        # recorded (before the write), then, on the retried step, after the write (before the intent clears).
        # Recovery runs after every crash. The base policy is read once, and pushes go only to FakeForge (other
        # tests cover real pushes), which keeps git subprocesses (~100 ms each on Windows) to a minimum.
        ops = ("claim", "publish", "mark-ready", "comment", "close", "release")
        start = time.monotonic()
        self.deps.publisher = MirrorOnlyPublisher(self.forge)
        self.policy = loop.load_policy(self.root, cfg.load(self.root), self.deps.git, str(self.bare))
        self.cycle_budget = 50  # 14 cycles without crashes, at most 2 more per crash, plus slack
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.runner.steps += [author(), reviewer()]
        self.crash_points = {(point, op) for op in ops for point in ("after-intent", "after-write")}
        j = self.run_until("waiting", ref)
        self.forge.merge_externally(str(j.change))
        j = self.run_until("done", ref)
        self.assertEqual(self.crash_points, set(), "crash points never reached")
        for o in ("claim", "open_change", "mark_ready", "comment", "close", "release"):
            self.assertEqual(self.writes(o), 1, o)
        self.assertEqual(len(self.forge.comments(str(j.change))), 1)
        self.assertIsNone(self.forge.owner(ref))
        self.assertLess(time.monotonic() - start, 60, "crash test exceeded its time bound")

    def test_ambiguous_write_left_for_recovery(self):
        ref = self.forge.add_item("x", labels=("factory-ready",))
        self.cycle()
        from af_engine.forge import APPLY_AMBIGUOUS
        self.forge.inject("claim", APPLY_AMBIGUOUS)
        loop.run_cycle(self.root, self.store, cfg.load(self.root), self.deps)
        j = self.job(ref)
        self.assertEqual((j.stage, j.intent.op), ("claim", "claim"))
        self.cycle()  # recovery sees the claim landed and advances
        j = self.job(ref)
        self.assertIsNone(j.intent)
        self.assertEqual(j.stage, "fix")
        self.assertEqual(self.writes("claim"), 1)


def loop_write_ops():
    return {"claim", "release", "open_change", "comment", "mark_ready", "merge", "close"}


if __name__ == "__main__":
    unittest.main()
