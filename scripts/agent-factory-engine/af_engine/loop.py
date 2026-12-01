"""The engine loop (E6): admit work items and advance each job one recoverable step per cycle.

Stages (state.STAGES), each one step:

  claim    claim the item on the forge                                   (intent: claim)
  fix      create the job worktree, run the author session
  publish  push the job branch to the fork, open or update a draft change (intent: publish)
  test     run the trusted local checks at the exact head
  gate     gate.decide -> review | repair | propose | merge | hold
  review   reviewer session on a read-only checkout of the exact head
  repair   author session again, with the findings
  propose  mark the change ready for review                              (intent: mark-ready)
  ready    post the gate summary on the change                           (intent: comment)
  waiting  wait for a person to merge or close the change
  merge    merge at the exact head (merge autonomy only)                 (intent: mark-ready, merge)
  close    close the work item after the change merged                   (intent: close)
  release  release the claim                                             (intent: release)
  done / released  terminal

Every forge write is journaled: the intent is persisted, the write made, and the intent cleared together with
the stage change in one atomic save. A crash anywhere leaves either no intent (nothing happened yet, or the step
completed) or a pending intent that `recovery.recover` reconciles against the forge on the next start.
"""

from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import checks as chk
from . import config as cfg
from . import gate
from . import session
from . import worktree as wt
from .forge import EngineForge, ForgeError, Outcome, op_marker, same_login
from .recovery import RECOVERY_PREFIX
from .state import STAGES, TERMINAL, Job, StateError, StateStore, Unreadable, iso
from .worktree import GitRunner, WorktreeError, run_git

BRANCH_PREFIX = "factory/"
CONSTITUTION = "docs/constitution.md"
CONDUCT = "docs/factory/conduct.md"
MAX_BACKOFF_MINUTES = 6 * 60
FINDINGS_CHARS = 5000
MERGE_METHOD = "squash"


class LoopError(Exception):
    """The cycle cannot run safely (policy unreadable, wrong identity, forge refused)."""


class PublishRefused(Exception):
    """The engine refuses to push: wrong remote, or a branch it does not own."""


# --- effects ----------------------------------------------------------------------------------------------------


class GitPublisher:
    """Pushes one job branch to the configured fork remote, and nothing else.

    Every push re-checks that each push URL of `remote` is `expected_url` (insteadOf rewrites included, since
    `git remote get-url --push` applies them), pushes exactly `<head>:refs/heads/factory/...`, and never force
    pushes except with a lease on the head the engine itself published last.
    """

    def __init__(self, repo_root: Path, remote: str, expected_url: str, git: GitRunner = run_git) -> None:
        self.repo_root = Path(repo_root)
        self.remote = remote
        self.expected_url = expected_url
        self.git = git

    def verify(self) -> None:
        verify_remote(self.repo_root, self.remote, self.expected_url, self.git, push=True)

    def push(self, branch: str, head: str, previous: str | None = None) -> None:
        if not branch.startswith(BRANCH_PREFIX) or not wt.is_sha(head):
            raise PublishRefused(f"refusing to push {head!r} to {branch!r}: only factory/* job branches at a sha")
        wt._check_ref("branch", branch)
        self.verify()
        refspec = f"{head}:refs/heads/{branch}"
        try:
            self.git(["push", "--no-verify", "--porcelain", self.remote, refspec], self.repo_root)
        except WorktreeError as e:
            if previous is None or not wt.is_sha(previous) or not _rejected(str(e)):
                raise
            # The author rewrote history on its own branch; replace only what the engine pushed itself.
            self.git(["push", "--no-verify", "--porcelain", f"--force-with-lease=refs/heads/{branch}:{previous}",
                      self.remote, refspec], self.repo_root)


def _rejected(text: str) -> bool:
    t = text.lower()
    return "non-fast-forward" in t or "[rejected]" in t or "fetch first" in t


def verify_remote(root: Path, remote: str, expected_url: str, git: GitRunner, push: bool) -> None:
    args = ["remote", "get-url", "--all"] + (["--push"] if push else []) + [remote]
    try:
        urls = [u.strip() for u in git(args, Path(root)).splitlines() if u.strip()]
    except WorktreeError as e:
        raise PublishRefused(f"git remote {remote!r} is not configured: {e}") from None
    want = cfg.normalize_url(expected_url)
    wrong = [u for u in urls if cfg.normalize_url(u) != want]
    if not urls or wrong:
        kind = "push" if push else "fetch"
        raise PublishRefused(f"remote {remote!r} {kind} URL {', '.join(wrong or ['(none)'])} is not {expected_url}")


@dataclass
class Deps:
    """Everything the loop touches outside its state directory, injectable for tests."""

    forge: EngineForge
    session_runner: session.Runner | None = None  # None: the real Copilot CLI
    check_runner: session.Runner | None = None  # None: subprocess.Popen
    git: GitRunner = run_git
    publisher: Any = None  # None: GitPublisher for [forge] remote
    remote_url: str | None = None  # expected URL of [forge] remote; None: [forge] url
    work_root: Path | None = None
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    env_source: Mapping[str, str] | None = None
    crash: Callable[[str, str], None] = lambda point, op: None  # fault injection: ("after-intent"|"after-write", op)


# --- policy (F3) ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Policy:
    """What this cycle may do: the stricter of the local config and the base branch's config."""

    base_sha: str
    level: str
    merge_strategy: str
    paused: bool
    halt: bool
    source: str  # "base" when the base commit carries engine.toml, else "local" (the gate then refuses)
    config: cfg.EngineConfig
    specs: tuple[chk.CheckSpec, ...]
    tests: chk.TestsSpec | None = None  # targeted tests mapping from the base commit (F3); None means no tests check

    @property
    def observe(self) -> bool:
        return self.level == "observe"

    @property
    def may_merge(self) -> bool:
        return self.level.startswith("merge-") and self.merge_strategy == "direct"


def resolve_base(root: Path, c: cfg.EngineConfig, git: GitRunner, expected_url: str) -> str:
    """Fetch `[forge] base` from the fork remote and return its commit sha."""
    remote, base = c.forge.remote, c.forge.base
    wt._check_ref("base branch", base)
    verify_remote(root, remote, expected_url, git, push=False)
    git(["fetch", "--quiet", "--no-tags", remote, f"+refs/heads/{base}:refs/remotes/{remote}/{base}"], Path(root))
    sha = git(["rev-parse", "--verify", f"refs/remotes/{remote}/{base}^{{commit}}"], Path(root)).strip().lower()
    if not wt.is_sha(sha):
        raise LoopError(f"cannot resolve {remote}/{base}: {sha!r}")
    return sha


def load_policy(root: Path, local: cfg.EngineConfig, git: GitRunner, expected_url: str) -> Policy:
    try:
        base_sha = resolve_base(root, local, git, expected_url)
    except (WorktreeError, PublishRefused) as e:
        raise LoopError(f"cannot read the base branch: {e}") from None

    def show(r: Path, sha: str) -> str | None:
        if not git(["ls-tree", "--name-only", sha, "--", chk.ENGINE_TOML], Path(r)).strip():
            return None
        return git(["show", f"{sha}:{chk.ENGINE_TOML}"], Path(r))

    try:
        text = show(root, base_sha)
        base = cfg.loads(text, f"{chk.ENGINE_TOML}@{base_sha[:12]}") if text is not None else None
        specs = chk.trusted_specs(root, base_sha, loader=show)
        tests = chk.trusted_tests(root, base_sha, loader=show)
    except (WorktreeError, cfg.ConfigError, chk.ChecksError) as e:
        raise LoopError(f"base branch policy is invalid: {e}") from None
    step = local.limits.step_minutes * 60
    specs = tuple(replace(s, timeout=min(s.timeout, step)) for s in specs)
    if tests is not None:
        tests = replace(tests, targets=tuple(replace(t, timeout=min(t.timeout, step)) for t in tests.targets))
    if base is None:
        return Policy(base_sha, local.autonomy.level, local.autonomy.merge_strategy, local.paused, local.halt,
                      "local", local, specs, tests)
    level = min(local.autonomy.level, base.autonomy.level, key=cfg.LEVELS.index)
    strategy = "direct" if "propose-only" not in (local.autonomy.merge_strategy, base.autonomy.merge_strategy) \
        else "propose-only"
    lg, bg = local.guardrails, base.guardrails
    guard = replace(lg, human_review_paths=tuple(dict.fromkeys((*lg.human_review_paths, *bg.human_review_paths))),
                    low_risk_max_files=min(lg.low_risk_max_files, bg.low_risk_max_files),
                    low_risk_max_lines=min(lg.low_risk_max_lines, bg.low_risk_max_lines))
    limits = replace(local.limits, max_jobs=min(local.limits.max_jobs, base.limits.max_jobs),
                     repair_rounds=min(local.limits.repair_rounds, base.limits.repair_rounds))
    effective = replace(local, guardrails=guard, limits=limits)
    if tests is not None:
        retry, baseline, max_retry = cfg.stricter_tests_policy(local.tests, tests)
        tests = replace(tests, retry_failures=retry, baseline=baseline, max_retry=max_retry)
    return Policy(base_sha, level, strategy, local.paused or base.paused, local.halt or base.halt, "base",
                  effective, specs, tests)


def role_settings(c: cfg.EngineConfig, role: str) -> session.RoleSettings:
    r = c.roles[role]
    return session.RoleSettings(model=r.model, credits=r.credits, continues=r.continues,
                                minutes=min(r.minutes, c.limits.step_minutes), denied_tools=tuple(r.denied_tools))


# --- the cycle --------------------------------------------------------------------------------------------------


@dataclass
class CycleReport:
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    admitted: list[str] = field(default_factory=list)
    dry_run: bool = False

    def add(self, text: str) -> None:
        self.lines.append(text)


def _parse_iso(text: str) -> dt.datetime:
    return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def run_cycle(root: Path, store: StateStore, local: cfg.EngineConfig, deps: Deps,
              policy: Policy | None = None) -> CycleReport:
    """One cycle after recovery: advance every job one step, then admit new work. Never raises for one job."""
    report = CycleReport()
    expected = deps.remote_url or local.forge.url
    if policy is None:
        policy = load_policy(root, local, deps.git, expected)
    report.dry_run = policy.observe
    if policy.halt:
        report.add("halt = true (local or base engine config): doing nothing")
        return report
    if not policy.observe:
        refusal = local.forge.write_refusal()
        if refusal:
            raise LoopError(f"forge writes refused: {refusal}")
    me = deps.forge.identity()
    if local.forge.identity and not same_login(me, local.forge.identity):
        raise LoopError(f"forge identity is {me!r}, but [forge] identity is {local.forge.identity!r}")
    publisher = deps.publisher or GitPublisher(root, local.forge.remote, expected, deps.git)
    c = _Cycle(Path(root), store, policy, deps, publisher, me, report)
    c.advance_all()
    c.intake()
    return report


class _Cycle:
    def __init__(self, root: Path, store: StateStore, policy: Policy, deps: Deps, publisher: Any, me: str,
                 report: CycleReport) -> None:
        self.root, self.store, self.policy, self.deps = root, store, policy, deps
        self.config = policy.config
        self.forge = deps.forge
        self.publisher = publisher
        self.me = me
        self.report = report
        self.work_root = deps.work_root or wt.default_work_root(root)

    # Plumbing

    def say(self, job: Job | str, text: str) -> None:
        self.report.add(f"{job if isinstance(job, str) else job.id}: {text}")

    def advance(self, job: Job, stage: str, **extra: Any) -> None:
        before = job.stage
        job.stage = stage
        job.attempts = 0
        job.extra.update(extra)
        self.store.save(job)
        self.store.log("job.stage", job=job.id, before=before, after=stage)

    def hold(self, job: Job, reason: str) -> None:
        self.store.park(job, reason, "human")
        self.say(job, f"held for a person: {reason}")

    def retry(self, job: Job, reason: str) -> None:
        job.attempts += 1
        lim = self.config.limits
        if job.attempts >= lim.max_attempts:
            self.hold(job, f"{reason} (failed {job.attempts} times)")
            return
        minutes = min(lim.retry_minutes * 2 ** (job.attempts - 1), MAX_BACKOFF_MINUTES)
        retry_at = iso(self.store.clock() + dt.timedelta(minutes=minutes))
        self.store.park(job, reason, "auto", retry_at)
        self.say(job, f"will retry at {retry_at}: {reason}")

    def write(self, job: Job, op: str, args: dict[str, Any], do: Callable[[Any], Outcome], nxt: str,
              on_ok: Callable[[Job], None] | None = None) -> str:
        """Journal one forge write. Returns the outcome value, or "pending" when recovery must reconcile it."""
        intent = self.store.begin_intent(job, op, {**args, "next": nxt})
        self.deps.crash("after-intent", op)
        try:
            outcome = do(intent)
        except ForgeError as e:
            self.say(job, f"{op}: forge error, left for recovery: {e}")
            return "pending"
        self.deps.crash("after-write", op)
        if outcome is Outcome.AMBIGUOUS:
            self.say(job, f"{op}: outcome unknown, left for recovery")
            return "pending"
        if outcome is Outcome.OK:
            job.attempts = 0
            if on_ok is not None:
                on_ok(job)
            self.store.finish_intent(job, "ok", stage=nxt)
            self.say(job, f"{op} done -> {nxt}")
            return "ok"
        self.store.finish_intent(job, outcome.value)
        return outcome.value

    def worktree(self, job: Job) -> Path:
        path = wt.create(self.root, job.id, job.extra["base"], job.branch, self.work_root, self.deps.git)
        return path

    def session_dir(self, job: Job, role: str) -> Path:
        n = sum(1 for s in job.extra.get("sessions", []) if s.get("role") == role) + 1
        return self.store.dir / "sessions" / job.id / f"{role}-{n}"

    def run_session(self, job: Job, role: str, workdir: Path, prompt_for: Callable[[Path], str],
                    expected_head: str | None = None) -> session.SessionResult:
        settings = role_settings(self.config, role)
        sdir = self.session_dir(job, role)
        req = session.SessionRequest.for_role(role, settings, workdir, prompt_for(sdir / "out" / "result.json"), sdir,
                                              expected_head=expected_head)
        res = session.run(req, runner=self.deps.session_runner, clock=self.deps.monotonic, sleep=self.deps.sleep,
                          env_source=self.deps.env_source)
        job.extra.setdefault("sessions", []).append({
            "role": role,
            "model": settings.model,
            "cap": settings.credits,
            "credits": res.usage.credits if res.usage else None,
            "status": res.status,
            "dir": str(sdir),
        })
        self.store.save(job)
        self.store.log("session.end", job=job.id, role=role, status=res.status, reason=res.reason)
        return res

    def item_prompt(self, job: Job) -> dict[str, Any]:
        it = self.forge.item(job.item)
        return {"number": job.item, "title": it.title, "body": it.body}

    # Driving

    def advance_all(self) -> None:
        for job in self.store.load_all():
            if isinstance(job, Unreadable):
                self.say(job.id, f"UNREADABLE ({job.error}); blocks new work")
                continue
            try:
                self.step(job)
            except Exception as e:  # one job's failure stays with that job
                self.report.errors.append(f"{job.id}: {type(e).__name__}: {e}")
                self.say(job, f"error in {job.stage}: {type(e).__name__}: {e}")
                if self.policy.observe:
                    continue
                try:
                    fresh = self.store.load(job.id)
                    if fresh.parked is None:
                        self.retry(fresh, f"error in {fresh.stage}: {type(e).__name__}: {e}")
                except (StateError, OSError) as e2:
                    self.report.errors.append(f"{job.id}: could not park: {e2}")

    def step(self, job: Job) -> None:
        if job.stage in TERMINAL:
            if self.policy.observe or job.intent is not None:
                return
            if job.stage == "done" and not job.extra.get("cleaned"):
                self.cleanup(job)
            elif job.stage == "released" and job.parked is None and job.extra.get("outcome") == "closed-unmerged":
                # Released through recovery: still tell a person the change was closed without merging.
                self.hold(job, f"change #{job.change} was closed without merging; claim released")
            return
        if job.stage not in STAGES:
            if not self.policy.observe:
                self.hold(job, f"unknown stage {job.stage!r}")
            return
        if job.intent is not None:
            self.say(job, f"pending {job.intent.op} intent; recovery reconciles it")
            return
        if job.parked is not None:
            if job.parked.kind == "human":
                self.watch_held(job)
                return
            if job.parked.reason.startswith(RECOVERY_PREFIX):
                self.say(job, f"parked: {job.parked.reason}")
                return
            if job.parked.retry_at and self.store.clock() < _parse_iso(job.parked.retry_at):
                self.say(job, f"parked until {job.parked.retry_at}: {job.parked.reason}")
                return
            if self.policy.observe:
                self.say(job, f"would retry {job.stage} ({job.parked.reason})")
                return
            self.store.unpark(job, "retry after backoff")
        if self.policy.observe:
            self.describe(job)
            return
        getattr(self, "stage_" + job.stage.replace("-", "_"))(job)

    def watch_held(self, job: Job) -> None:
        """A held job's change may still be merged or closed by a person; finish the bookkeeping then."""
        if job.change is None:
            self.say(job, f"held: {job.parked.reason}")
            return
        ch = self.forge.change(str(job.change))
        if ch.state == "open":
            self.say(job, f"held: {job.parked.reason}")
            return
        if self.policy.observe:
            self.say(job, f"would record that change #{job.change} was {ch.state}")
            return
        self.store.unpark(job, f"change #{job.change} {ch.state}")
        self.observed_end(job, ch.state)

    def observed_end(self, job: Job, state: str) -> None:
        if state == "merged":
            self.advance(job, "close", outcome="merged")
            self.say(job, f"change #{job.change} merged -> close")
        else:
            self.advance(job, "release", outcome="closed-unmerged")
            self.say(job, f"change #{job.change} closed without merging -> release")

    def cleanup(self, job: Job) -> None:
        try:
            wt.remove(self.work_root / job.id, repo_root=self.root, git=self.deps.git)
        except (WorktreeError, OSError) as e:
            self.say(job, f"could not remove worktree: {e}")
            return
        job.extra["cleaned"] = True
        self.store.save(job)

    # Stages

    def stage_claim(self, job: Job) -> None:
        r = self.write(job, "claim", {"item": job.item, "claimant": self.me},
                       lambda i: self.forge.claim(job.item, self.me, i.id), "fix")
        if r == "conflict":
            # Never held, so there is nothing to release; terminal, so it frees its slot.
            self.advance(job, "released", outcome="claimed-elsewhere")
            self.hold(job, f"item #{job.item} is claimed by someone else")
        elif r == "refused":
            self.retry(job, "forge refused the claim")

    def stage_fix(self, job: Job) -> None:
        if job.branch is None:
            job.branch = f"{BRANCH_PREFIX}{job.id}"
            job.extra["base"] = self.policy.base_sha
            self.store.save(job)
        path = self.worktree(job)
        item = self.item_prompt(job)
        res = self.run_session(job, "author", path,
                               lambda rp: session.author_prompt(item, CONSTITUTION, CONDUCT, rp))
        self.after_author(job, path, res, previous=None)

    def after_author(self, job: Job, path: Path, res: session.SessionResult, previous: str | None) -> None:
        if res.status != "completed":
            self.retry(job, f"author session {res.status}: {res.reason}")
            return
        if res.result["status"] == "blocked":
            self.hold(job, f"author blocked: {res.result.get('notes') or res.result['summary']}"[:500])
            return
        commits = wt.commits_since(path, job.extra["base"], self.deps.git)
        head = wt.head(path, self.deps.git)
        if not commits or head == previous:
            self.hold(job, "author reported done but committed nothing new")
            return
        job.head = head
        job.extra["summary"] = res.result["summary"]
        job.extra["tests"] = res.result.get("tests", [])
        self.advance(job, "publish")
        self.say(job, f"author committed {head[:12]} -> publish")

    def stage_publish(self, job: Job) -> None:
        head, branch = job.head, job.branch
        it = self.forge.item(job.item)
        title = f"{it.title} (#{job.item})"[:250]
        summary = job.extra.get("summary", "")
        tests = "".join(f"\n- {t}" for t in job.extra.get("tests", []))
        body = (f"Draft change by the agent factory engine for #{job.item}.\n\n{summary}\n\nTests run by the author:"
                f"{tests or ' (none listed)'}\n\nThe engine gates this change; a person decides whether it merges.")
        previous = job.extra.get("published")

        def do(intent: Any) -> Outcome:
            self.publisher.push(branch, head, previous)
            outcome, ref = self.forge.open_change(branch, self.config.forge.base, title, body, draft=True,
                                                  item=job.item)
            if outcome is Outcome.OK and ref is not None:
                job.change = int(ref)
            return outcome

        try:
            r = self.write(job, "publish", {"branch": branch, "head": head}, do, "test",
                           on_ok=lambda j: j.extra.update(published=head))
        except PublishRefused as e:
            self.store.finish_intent(job, "refused")
            self.hold(job, f"push refused: {e}")
            return
        except WorktreeError as e:
            self.store.finish_intent(job, "failed")
            self.retry(job, f"push failed: {e}")
            return
        if r in ("conflict", "refused"):
            self.retry(job, f"forge {r} opening the change")

    def stage_test(self, job: Job) -> None:
        if job.change is None:
            found = self.forge.find_change(job.branch)
            if found is None or found.state != "open":
                self.advance(job, "publish")
                return
            job.change = int(found.ref)
            job.extra.setdefault("published", job.head)
            self.store.save(job)
        path = self.worktree(job)
        if wt.head(path, self.deps.git) != job.head:
            self.hold(job, f"worktree head is not the published head {job.head}")
            return
        env = dict(self.deps.env_source) if self.deps.env_source is not None else None
        results = chk.run_checks(path, job.head, self.policy.specs, runner=self.deps.check_runner,
                                 clock=self.deps.monotonic, state_dir=self.store.dir, sleep=self.deps.sleep,
                                 env_source=env)
        if self.policy.tests is not None:
            try:
                files = chk.changed_files(path, job.extra["base"], job.head, self.deps.git)
            except chk.ChecksError as e:
                self.retry(job, f"targeted tests: {e}")
                return
            results.append(chk.run_tests(path, job.head, self.policy.tests, files, results,
                                         runner=self.deps.check_runner, clock=self.deps.monotonic,
                                         state_dir=self.store.dir, sleep=self.deps.sleep, env_source=env,
                                         base=job.extra["base"], repo_root=self.root,
                                         build=next((s for s in self.policy.specs if s.id == "build"), None),
                                         git=self.deps.git))
        job.extra["checks"] = [{"id": r.id, "ok": r.ok, "head": r.head, "reason": r.reason, "details": r.details,
                                "repair_details": r.repair_details, "blocked": r.blocked} for r in results]
        self.advance(job, "gate")
        failed = [r.id for r in results if not r.ok]
        self.say(job, f"checks at {job.head[:12]}: {'failed ' + ', '.join(failed) if failed else 'passed'} -> gate")

    def facts(self, job: Job) -> gate.Facts:
        ref = str(job.change)
        try:
            change = self.forge.change(ref)
        except ForgeError:
            change = None
        try:
            files = self.forge.changed_files(ref, job.head) if job.head else None
        except ForgeError:
            files = None
        try:
            forge_checks = self.forge.checks(job.head) if job.head else None
        except ForgeError:
            forge_checks = None
        local = job.extra.get("checks")
        local_checks = [(c["id"], bool(c["ok"]), c["head"]) for c in local] if isinstance(local, list) else None
        rv = job.extra.get("review")
        authors = [s for s in job.extra.get("sessions", []) if s.get("role") == "author"]
        author_model = authors[-1].get("model") if authors else None
        review = gate.ReviewFacts(rv["verdict"], rv["head"], author_model, rv.get("model")) if rv else None
        sessions = job.extra.get("sessions", [])
        readable = bool(sessions) and all(s.get("credits") is not None for s in sessions)
        within = all(s.get("credits") is None or s["credits"] <= s.get("cap", 0) for s in sessions)
        credits = sum(s["credits"] for s in sessions if s.get("credits") is not None) if sessions else None
        g, lim = self.config.guardrails, self.config.limits
        return gate.Facts(
            level=self.policy.level, merge_strategy=self.policy.merge_strategy, change=change, head=job.head,
            files=files, local_checks=local_checks, forge_checks=forge_checks, review=review,
            usage=gate.UsageFacts(credits, within, readable), repair_round=job.repair_round,
            repair_limit=lim.repair_rounds, human_review_paths=g.human_review_paths,
            low_risk_max_files=g.low_risk_max_files, low_risk_max_lines=g.low_risk_max_lines,
            policy_source=self.policy.source,
        )

    def stage_gate(self, job: Job) -> None:
        facts = self.facts(job)
        if facts.change is not None and facts.change.state != "open":
            self.observed_end(job, facts.change.state)
            return
        d = gate.decide(facts)
        job.extra["decision"] = {"action": d.action, "reason": d.reason, "details": d.details, "head": job.head}
        self.say(job, f"gate: {d.action}: {d.reason}")
        if d.action == gate.WAIT:
            if facts.local_checks is None or "stale" in d.details:
                self.advance(job, "test")
            else:
                self.store.save(job)
        elif d.action == gate.REVIEW:
            self.advance(job, "review")
        elif d.action == gate.REPAIR:
            job.repair_round += 1
            self.advance(job, "repair")
        elif d.action == gate.READY:
            self.advance(job, "propose")
        elif d.action == gate.MERGE and self.policy.may_merge:
            self.advance(job, "merge")
        else:
            self.store.save(job)
            self.hold(job, f"gate {d.action}: {d.reason}")

    def stage_review(self, job: Job) -> None:
        settings = role_settings(self.config, "reviewer")
        authors = [s for s in job.extra.get("sessions", []) if s.get("role") == "author"]
        author_model = authors[-1].get("model") if authors else None
        if not settings.model or not author_model or settings.model.casefold() == author_model.casefold():
            self.hold(job, "reviewer model must be set and differ from the author's (F2)")
            return
        head, base = job.head, job.extra["base"]
        path = wt.checkout_readonly(self.root, head, self.work_root, self.deps.git)
        try:
            stat = self.deps.git(["diff", "--stat", base, head], self.root)
            res = self.run_session(job, "reviewer", path, lambda rp: session.reviewer_prompt(head, base, stat, rp),
                                   expected_head=head)
        finally:
            try:
                wt.remove(path, repo_root=self.root, git=self.deps.git)
            except (WorktreeError, OSError):
                pass
        if res.status != "completed":
            self.retry(job, f"reviewer session {res.status}: {res.reason}")
            return
        job.extra["review"] = {**res.result, "model": settings.model}
        self.advance(job, "gate")
        self.say(job, f"review at {head[:12]}: {res.result['verdict']} -> gate")

    def stage_repair(self, job: Job) -> None:
        path = self.worktree(job)
        item = self.item_prompt(job)
        findings = self.findings(job)
        previous = job.head

        def prompt(rp: Path) -> str:
            text = session.author_prompt(item, CONSTITUTION, CONDUCT, rp)
            return (f"{text}\nThis is repair round {job.repair_round} of {self.config.limits.repair_rounds}. Your "
                    f"earlier commits are on this branch at {previous}. Address the findings below with new commits "
                    f"on top (do not rewrite history):\n{session.fence('findings', findings, FINDINGS_CHARS)}\n")

        res = self.run_session(job, "author", path, prompt)
        self.after_author(job, path, res, previous=previous)

    def findings(self, job: Job) -> str:
        lines = []
        decision = job.extra.get("decision", {})
        lines.append(f"Gate: {decision.get('reason', '')}")
        for c in job.extra.get("checks", []):
            if c.get("ok"):
                continue
            verb = "not run" if c.get("blocked") else "failed"
            lines.append(f"Check {c['id']} {verb} at {c['head']}: {c.get('reason', '')}")
            # For targeted tests, only the failures the change introduced (not flaky or pre-existing ones).
            if c.get("repair_details") or c.get("details"):
                lines.append(c.get("repair_details") or c["details"])
        rv = job.extra.get("review")
        if rv and rv.get("verdict") == "request-changes":
            for f in rv.get("findings", []):
                where = f"{f.get('path', '')}:{f.get('line')}" if f.get("line") is not None else f.get("path", "")
                lines.append(f"[{f.get('severity', '')}] {where} {f['body']}")
        return "\n".join(lines)

    def stage_propose(self, job: Job) -> None:
        ref, head = str(job.change), job.head
        r = self.write(job, "mark-ready", {"change": ref, "head": head},
                       lambda i: self.forge.mark_ready(ref, head), "ready")
        if r == "conflict":
            self.hold(job, f"change #{ref} is no longer at {head}; someone else pushed")
        elif r == "refused":
            self.hold(job, f"forge refused to mark change #{ref} ready")

    def summary(self, job: Job, op_id: str) -> str:
        d = job.extra.get("decision", {})
        checks = ", ".join(f"{c['id']} {'passed' if c['ok'] else 'FAILED'}"
                           + (f" ({c['reason']})" if c.get("reason") and c["id"] == chk.TESTS_ID else "")
                           for c in job.extra.get("checks", []))
        tests = next((c for c in job.extra.get("checks", []) if c["id"] == chk.TESTS_ID and c.get("details")), None)
        triage = ("\n\nTargeted tests:\n\n```text\n" + tests["details"].replace("`", "'") + "\n```") if tests else ""
        rv = job.extra.get("review", {})
        sessions = job.extra.get("sessions", [])
        credits = sum(s["credits"] for s in sessions if s.get("credits") is not None)
        return (
            f"**Agent factory gate: ready for review** at `{job.head}`.\n\n"
            f"- Gate: {d.get('reason', '')}\n"
            f"- Local checks: {checks or 'none'}\n"
            f"- Review: {rv.get('verdict', '?')} by `{rv.get('model', '?')}`\n"
            f"- Repair rounds: {job.repair_round} of {self.config.limits.repair_rounds}\n"
            f"- Sessions: {len(sessions)}, about {credits:g} credits{triage}\n\n"
            f"Autonomy is `{self.policy.level}`: a person decides whether this merges. Work item: #{job.item}\n\n"
            f"{op_marker(op_id)}"
        )

    def stage_ready(self, job: Job) -> None:
        ref = str(job.change)
        r = self.write(job, "comment", {"ref": ref}, lambda i: self.forge.comment(ref, self.summary(job, i.id)),
                       "waiting")
        if r in ("conflict", "refused"):
            self.retry(job, f"forge {r} the gate summary comment")

    def stage_waiting(self, job: Job) -> None:
        ch = self.forge.change(str(job.change))
        if ch.state != "open":
            self.observed_end(job, ch.state)
        elif ch.head != job.head:
            self.hold(job, f"change #{job.change} moved to {ch.head} after the gate passed {job.head}")
        else:
            self.say(job, f"waiting for a person to merge change #{job.change}")

    def stage_merge(self, job: Job) -> None:
        facts = self.facts(job)
        if facts.change is not None and facts.change.state != "open":
            self.observed_end(job, facts.change.state)
            return
        d = gate.decide(facts)
        if d.action != gate.MERGE or not self.policy.may_merge:
            self.say(job, f"gate no longer allows merging ({d.action}: {d.reason}) -> gate")
            self.advance(job, "gate")
            return
        ref, head = str(job.change), job.head
        if facts.change.draft:
            r = self.write(job, "mark-ready", {"change": ref, "head": head},
                           lambda i: self.forge.mark_ready(ref, head), "merge")
        else:
            r = self.write(job, "merge", {"change": ref, "head": head},
                           lambda i: self.forge.merge(ref, head, MERGE_METHOD), "close",
                           on_ok=lambda j: j.extra.update(outcome="merged"))
        if r in ("conflict", "refused"):
            self.hold(job, f"forge {r} merging change #{ref} at {head}")

    def stage_close(self, job: Job) -> None:
        r = self.write(job, "close", {"item": job.item}, lambda i: self.forge.close(job.item, "completed"), "release")
        if r in ("conflict", "refused"):
            self.retry(job, f"forge {r} closing item #{job.item}")

    def stage_release(self, job: Job) -> None:
        nxt = "released" if job.extra.get("outcome") == "closed-unmerged" else "done"
        r = self.write(job, "release", {"item": job.item, "claimant": self.me},
                       lambda i: self.forge.release(job.item, self.me, i.id), nxt)
        if r == "ok":
            if nxt == "released":
                self.hold(job, f"change #{job.change} was closed without merging; claim released")
            else:
                self.cleanup(job)
        elif r in ("conflict", "refused"):
            self.retry(job, f"forge {r} releasing item #{job.item}")

    # Observe: describe, never act

    def describe(self, job: Job) -> None:
        what = {
            "claim": f"claim item #{job.item}",
            "fix": "create the job worktree and run the author session",
            "publish": f"push {job.branch} to the fork and open or update the draft change",
            "test": f"run local checks at {job.head}",
            "review": f"run the reviewer session at {job.head}",
            "repair": f"run author repair round {job.repair_round}",
            "propose": f"mark change #{job.change} ready for review",
            "ready": f"post the gate summary on change #{job.change}",
            "waiting": f"check whether change #{job.change} was merged or closed",
            "merge": f"merge change #{job.change} at {job.head}",
            "close": f"close item #{job.item}",
            "release": f"release the claim on item #{job.item}",
        }
        if job.stage == "gate":
            d = gate.decide(self.facts(job))
            self.say(job, f"would act on gate decision {d.action}: {d.reason}")
            return
        self.say(job, f"would {what.get(job.stage, job.stage)}")

    # Intake

    def intake(self) -> None:
        jobs = self.store.load_all()
        if any(isinstance(j, Unreadable) for j in jobs):
            self.report.add("intake: blocked by unreadable job record(s)")
            return
        if self.policy.paused:
            self.report.add("intake: paused = true; no new work")
            return
        active = [j for j in jobs if j.stage not in TERMINAL]
        slots = self.config.limits.max_jobs - len(active)
        if slots <= 0:
            self.report.add(f"intake: {len(active)} of {self.config.limits.max_jobs} job slots in use")
            return
        tracked = {j.item for j in jobs}
        a = self.config.autonomy
        for it in self.forge.items(a.ready_label):
            if slots <= 0:
                break
            if it.ref in tracked or a.hold_label in it.labels:
                continue
            if self.forge.owner(it.ref) is not None:
                continue
            job_id = f"issue-{it.ref}"
            if self.policy.observe:
                self.say(job_id, f"would admit item #{it.ref} ({it.title[:80]})")
            else:
                self.store.create(job_id, it.ref, "claim")
                self.say(job_id, f"admitted item #{it.ref}")
            self.report.admitted.append(job_id)
            slots -= 1
