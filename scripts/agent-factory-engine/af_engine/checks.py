"""Head-bound checks (E4): run the trusted check commands for one exact head and remember the results.

Check definitions come from the base commit's `.agent-factory/engine.toml` (F3), never from the change under
test. Results are bound to the head SHA: the worktree HEAD is verified before and after each check, and results
are cached per (head, check id) under the controller's state directory, which the agent's worktree cannot reach
by path (a cache inside the worktree could be planted by the author).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import tomllib
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from . import config as cfg
from . import gate
from . import session
from . import worktree as wt
from .worktree import GitRunner, WorktreeError, head as git_head, is_sha, run_git

ENGINE_TOML = ".agent-factory/engine.toml"
CHECKS_DIR = "checks"
BASELINE_DIR = "baseline"
CACHE_FILE = "results.json"
TESTS_ID = cfg.TESTS_CHECK_ID
TESTS_ARGV_VERSION = "dotnet-test-project-no-build-trx-v2"  # bump when the test command line changes
DOTNET_DIR = ".dotnet"
DOTNET_EXE = "dotnet.exe"
DETAIL_LINES = 20
DETAIL_CHARS = 1500
TESTS_DETAIL_CHARS = 6000  # the human summary of new / flaky / pre-existing failures
REPAIR_DETAIL_CHARS = 3000
NAMES_SHOWN = 20
NAME_CHARS = 300
FILTER_CHARS = 8000  # per retry or baseline run: --filter-method arguments are batched under this many characters
MTP_TESTS_FAILED = 2  # Microsoft.Testing.Platform exit code: at least one test failed
MTP_ZERO_TESTS = 8  # Microsoft.Testing.Platform exit code: no test ran
TRX_NS = "{http://microsoft.com/schemas/VisualStudio/TeamTest/2010}"
TRX_FAILED = frozenset({"Failed", "Error", "Timeout", "Aborted"})
_FAILURE_LINE = re.compile(r"\b(failed|error|exception|assert)", re.IGNORECASE)
_FAILED_TEST = re.compile(r"^failed (\S.*?) \((?:\d+(?:ms|d|h|m|s) ?)+\)\s*$")
_SUMMARY_FAILED = re.compile(r"^\s*failed:\s*(\d+)\s*$")


class ChecksError(Exception):
    """Check definitions are invalid or unreadable."""


@dataclass(frozen=True)
class CheckSpec:
    id: str
    argv: tuple[str, ...]
    timeout: int = 3600

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps([self.id, list(self.argv), self.timeout]).encode()).hexdigest()


DEFAULT_SPECS = (CheckSpec("build", ("cmd", "/c", "build.cmd"), 3600),)


@dataclass(frozen=True)
class CheckResult:
    id: str
    ok: bool
    head: str
    exit_code: int | None
    duration: float
    log_path: Path | None
    timed_out: bool = False
    reason: str = ""
    details: str = ""  # bounded excerpt or summary (untrusted: it comes from the head's output)
    blocked: bool = False  # not run because an earlier check did not pass
    repair_details: str = ""  # what the author can act on, when narrower than `details` (only new test failures)


@dataclass(frozen=True)
class TestTarget:
    id: str
    paths: tuple[str, ...]
    project: str
    timeout: int = 3600


@dataclass(frozen=True)
class TestsSpec:
    """Trusted targeted-tests mapping from the base commit (F3): changed files -> test projects."""

    targets: tuple[TestTarget, ...] = ()
    require_for: tuple[str, ...] = ()
    exempt: tuple[str, ...] = ()
    retry_failures: bool = True
    baseline: bool = True
    max_retry: int = cfg.TESTS_DEFAULT_MAX_RETRY

    def select(self, files: Sequence[str]) -> tuple[list[TestTarget], list[str]]:
        """(targets to run, in config order; changed files under `require_for` that map to no target)."""
        norm = sorted({gate.normalize_path(f) for f in files if f})
        hit = lambda f, pats: any(gate.matches(f, p) for p in pats)  # noqa: E731
        selected = [t for t in self.targets if any(hit(f, t.paths) for f in norm)]
        uncovered = [f for f in norm if hit(f, self.require_for) and not hit(f, self.exempt)
                     and not any(hit(f, t.paths) for t in self.targets)]
        return selected, uncovered


def tests_fingerprint(selected: Sequence[TestTarget], spec: TestsSpec | None = None, base: str | None = None,
                      build: CheckSpec | None = None) -> str:
    spec = spec or TestsSpec()
    policy = [spec.retry_failures, spec.baseline, spec.max_retry]
    if spec.baseline:
        policy += [base, build.fingerprint() if build else None]
    return hashlib.sha256(json.dumps([TESTS_ARGV_VERSION, [[t.id, t.project, t.timeout] for t in selected], policy])
                          .encode()).hexdigest()


# --- trusted definitions ----------------------------------------------------------------------------------------


def git_show_base(repo_root: Path, base_sha: str) -> str | None:
    """`.agent-factory/engine.toml` as it is at `base_sha`, or None when that commit has no such file."""
    listing = run_git(["ls-tree", "--name-only", base_sha, "--", ENGINE_TOML], Path(repo_root))
    if not listing.strip():
        return None
    return run_git(["show", f"{base_sha}:{ENGINE_TOML}"], Path(repo_root))


def _base_toml(repo_root: Path, base_sha: str, loader: Callable[[Path, str], str | None]) -> dict[str, Any] | None:
    if not is_sha(base_sha):
        raise ChecksError(f"base must be a full commit sha, got {base_sha!r}")
    try:
        text = loader(Path(repo_root), base_sha.lower())
    except WorktreeError as e:
        raise ChecksError(f"cannot read {ENGINE_TOML} at {base_sha}: {e}") from None
    if text is None:
        return None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ChecksError(f"{ENGINE_TOML}@{base_sha[:12]}: invalid TOML: {e}") from None


def trusted_specs(
    repo_root: Path,
    base_sha: str,
    loader: Callable[[Path, str], str | None] = git_show_base,
) -> list[CheckSpec]:
    """Parse `[[checks]]` from the base commit's engine.toml; absent file or table means the default build check.

    An invalid definition is an error, not a silent fallback.
    """
    data = _base_toml(repo_root, base_sha, loader)
    if data is None or "checks" not in data:
        return list(DEFAULT_SPECS)
    try:
        defs = cfg.parse_checks(data["checks"], f"{ENGINE_TOML}@{base_sha[:12]}")
    except cfg.ConfigError as e:
        raise ChecksError(str(e)) from None
    return [CheckSpec(d.id, d.run, d.timeout) for d in defs]


def trusted_tests(
    repo_root: Path,
    base_sha: str,
    loader: Callable[[Path, str], str | None] = git_show_base,
) -> TestsSpec | None:
    """Parse `[tests]` and `[[test_targets]]` from the base commit's engine.toml (F3); None when neither is there.

    The mapping is never read from the change under test, so an author cannot steer which tests run.
    """
    data = _base_toml(repo_root, base_sha, loader)
    if data is None:
        return None
    source = f"{ENGINE_TOML}@{base_sha[:12]}"
    try:
        checks = cfg.parse_checks(data.get("checks"), source)
        d = cfg.parse_tests(data.get("tests"), data.get("test_targets"), source)
        cfg.check_tests_id(checks, d, source)
    except cfg.ConfigError as e:
        raise ChecksError(str(e)) from None
    if d is None:
        return None
    return TestsSpec(tuple(TestTarget(t.id, t.paths, t.project, t.timeout) for t in d.targets), d.require_for,
                     d.exempt, d.retry_failures, d.baseline, d.max_retry)


def changed_files(workdir: Path, base: str, head: str, git: GitRunner = run_git) -> list[str]:
    """Paths changed between the merge base of `base` and `head` (`git diff base...head`); renames count as both
    the old and the new path."""
    if not is_sha(base) or not is_sha(head):
        raise ChecksError(f"base and head must be full commit shas, got {base!r}, {head!r}")
    try:
        out = git(["diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", f"{base.lower()}...{head.lower()}",
                   "--"], Path(workdir))
    except WorktreeError as e:
        raise ChecksError(f"cannot list changed files: {e}") from None
    return [p for p in out.split("\0") if p.strip()]


# --- running ----------------------------------------------------------------------------------------------------


def _load_cache(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_cache(path: Path, cache: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _from_cache(entry: Any, cid: str, fingerprint: str, head: str) -> CheckResult | None:
    if not isinstance(entry, dict) or entry.get("fingerprint") != fingerprint or entry.get("head") != head:
        return None
    try:
        return CheckResult(
            id=cid,
            ok=bool(entry["ok"]),
            head=head,
            exit_code=entry["exit_code"],
            duration=float(entry["duration"]),
            log_path=Path(entry["log_path"]) if entry.get("log_path") else None,
            timed_out=bool(entry.get("timed_out", False)),
            reason=str(entry.get("reason", "")),
            details=str(entry.get("details", "")),
            repair_details=str(entry.get("repair_details", "")),
        )
    except (KeyError, TypeError, ValueError):
        return None


def run_checks(
    workdir: Path,
    head: str,
    specs: Sequence[CheckSpec],
    runner: session.Runner | None = None,
    clock: Callable[[], float] = time.monotonic,
    *,
    state_dir: Path,
    sleep: Callable[[float], None] = time.sleep,
    head_reader: Callable[[Path], str] = git_head,
    env_source: dict[str, str] | None = None,
) -> list[CheckResult]:
    """Run each check against `workdir` at exactly `head`. `state_dir` is the controller's `.factory` directory;
    logs go to `<state_dir>/checks/<head>/<id>.log`. A head's checks run once; later calls return the cache."""
    if not is_sha(head):
        raise ChecksError(f"head must be a full commit sha, got {head!r}")
    head = head.lower()
    runner = runner or subprocess.Popen
    out_dir = Path(state_dir) / CHECKS_DIR / head
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = out_dir / CACHE_FILE
    cache = _load_cache(cache_path)
    env = session.scrub_env(env_source)
    env["GIT_TERMINAL_PROMPT"] = "0"

    def moved(spec: CheckSpec, log: Path | None, actual: str) -> CheckResult:
        return CheckResult(spec.id, False, head, None, 0.0, log, False, f"head moved (worktree at {actual or '?'})")

    def current() -> str:
        try:
            return head_reader(Path(workdir))
        except WorktreeError:
            return ""

    results: list[CheckResult] = []
    for i, spec in enumerate(specs):
        cached = _from_cache(cache.get(spec.id), spec.id, spec.fingerprint(), head)
        if cached is not None:
            results.append(cached)
            continue
        actual = current()
        if actual != head:
            results += [moved(s, None, actual) for s in specs[i:]]
            return results
        log = out_dir / f"{spec.id}.log"
        start = clock()
        with open(log, "wb") as f:
            f.write(f"# check {spec.id} at {head}: {list(spec.argv)}\n".encode("utf-8"))
            f.flush()
            try:
                proc = runner(
                    list(spec.argv),
                    cwd=str(workdir),
                    env=env,
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    creationflags=session._creationflags(),
                )
            except OSError as e:
                results.append(CheckResult(spec.id, False, head, None, 0.0, log, False, f"could not start: {e}"))
                continue
            code, timed_out = session.wait_bounded(proc, spec.timeout, clock, sleep)
        duration = clock() - start
        actual = current()
        if actual != head:
            results.append(moved(spec, log, actual))
            results += [moved(s, None, actual) for s in specs[i + 1 :]]
            return results
        reason = f"timed out after {spec.timeout}s" if timed_out else ("" if code == 0 else f"exit code {code}")
        r = CheckResult(spec.id, code == 0 and not timed_out, head, code, duration, log, timed_out, reason)
        results.append(r)
        entry = asdict(r)
        entry["log_path"] = str(log)
        entry["fingerprint"] = spec.fingerprint()
        cache[spec.id] = entry
        _save_cache(cache_path, cache)
    return results


# --- targeted tests ---------------------------------------------------------------------------------------------


def _short(items: Sequence[str], limit: int = 10) -> str:
    shown = ", ".join(items[:limit])
    return shown + (f" (+{len(items) - limit} more)" if len(items) > limit else "")


def _project_name(t: TestTarget) -> str:
    return t.project.rsplit("/", 1)[-1]


def _excerpt(log: Path, name: str) -> str:
    """The last failure-looking lines of a test log (bounded), or its tail when none look like failures."""
    try:
        with open(log, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 65536))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    lines = [ln.rstrip() for ln in text.splitlines()[1:] if ln.strip()]
    picked = [ln for ln in lines if _FAILURE_LINE.search(ln)][-DETAIL_LINES:] or lines[-10:]
    return "\n".join(f"[{name}] {ln[:300]}" for ln in picked)


def tests_env(workdir: Path, env_source: dict[str, str] | None) -> dict[str, str]:
    """Scrubbed environment with the worktree's repo-local SDK first on PATH and as DOTNET_ROOT."""
    env = session.scrub_env(env_source)
    dotnet_dir = str(Path(workdir) / DOTNET_DIR)
    path = ""
    for k in [k for k in env if k.upper() == "PATH"]:
        path = env.pop(k)
    env.update({
        "PATH": dotnet_dir + (os.pathsep + path if path else ""),
        "DOTNET_ROOT": dotnet_dir,
        "DOTNET_MULTILEVEL_LOOKUP": "0",
        "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        "DOTNET_NOLOGO": "1",
        "GIT_TERMINAL_PROMPT": "0",
    })
    return env


def tests_argv(workdir: Path, t: TestTarget, results_dir: Path | None = None, methods: Sequence[str] = (),
               trx_name: str | None = None) -> list[str]:
    # The repo's global.json selects Microsoft.Testing.Platform, whose `dotnet test` takes the project via --project;
    # arguments after `--` go to the test application (xUnit v3): TRX report and method filters.
    argv = [str(Path(workdir) / DOTNET_DIR / DOTNET_EXE), "test", "--project", t.project.replace("/", os.sep),
            "--no-build"]
    extra: list[str] = []
    if results_dir is not None:
        extra += ["--results-directory", str(results_dir), "--report-trx"]
        if trx_name:
            extra += ["--report-trx-filename", trx_name]
    for m in methods:
        extra += ["--filter-method", m]
    return argv + (["--", *extra] if extra else [])


@dataclass
class TestRun:
    """Failed and passed tests identified in one run (or batch of runs) of a test project."""

    failed: dict[str, str] = field(default_factory=dict)  # display name -> first message line
    passed: set[str] = field(default_factory=set)
    occurrences: int = 0  # failed results seen, counting repeats of a display name
    summary: int | None = None  # the `failed: N` total(s) the platform printed, when it printed one
    source: str = ""  # "trx" or "log"


def _first_line(text: str | None) -> str:
    for ln in (text or "").splitlines():
        if ln.strip():
            return ln.strip()[:200]
    return ""


def parse_trx(results_dir: Path) -> TestRun | None:
    """Failed / passed test display names from every `*.trx` report in `results_dir`; None when there is none
    (or one is unreadable: the caller then falls back to the log)."""
    reports = sorted(Path(results_dir).glob("*.trx")) if Path(results_dir).is_dir() else []
    if not reports:
        return None
    run = TestRun(source="trx")
    tag = TRX_NS + "UnitTestResult"
    msg_path = f"{TRX_NS}Output/{TRX_NS}ErrorInfo/{TRX_NS}Message"
    try:
        for report in reports:
            for _, elem in ET.iterparse(report, events=("end",)):
                if elem.tag != tag:
                    continue
                name, outcome = elem.get("testName") or "", elem.get("outcome") or ""
                if name and outcome in TRX_FAILED:
                    run.occurrences += 1
                    run.failed.setdefault(name, _first_line(elem.findtext(msg_path)))
                elif name and outcome == "Passed":
                    run.passed.add(name)
                elem.clear()
    except (ET.ParseError, OSError):
        return None
    return run


def parse_log(log: Path) -> TestRun:
    """Fallback: `failed <display name> (<duration>)` lines and `Test run summary` failed counts of an MTP log."""
    run = TestRun(source="log")
    try:
        lines = Path(log).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return run
    in_summary = False
    pending: str | None = None  # the failed test whose message is the next indented line
    for ln in lines:
        m = _FAILED_TEST.match(ln)
        if m:
            run.occurrences += 1
            pending = m.group(1)
            run.failed.setdefault(pending, "")
            in_summary = False
            continue
        if ln.startswith("Test run summary:"):
            in_summary, pending = True, None
            continue
        if in_summary:
            s = _SUMMARY_FAILED.match(ln)
            if s:
                run.summary = (run.summary or 0) + int(s.group(1))
            elif not ln.startswith(" "):
                in_summary = False
            continue
        if pending is not None:
            if not ln.startswith(" "):
                pending = None
            elif ln.strip() and not ln.startswith("  from "):
                if not run.failed[pending]:
                    run.failed[pending] = ln.strip()[:200]
                pending = None
    return run


def filter_method(display: str) -> str:
    """The `--filter-method` value for a test display name: drop the theory arguments and generic arguments."""
    name = display.split("(", 1)[0].strip()
    return name.split("<", 1)[0] if name.endswith(">") else name


def _batches(methods: Sequence[str]) -> list[list[str]]:
    out: list[list[str]] = []
    size = 0
    for m in methods:
        cost = len(m) + len(" --filter-method ") + 2
        if out and size + cost <= FILTER_CHARS:
            out[-1].append(m)
            size += cost
        else:
            out.append([m])
            size = cost
    return out


def _reset_dir(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)


def _project_problem(workdir: Path, t: TestTarget) -> str | None:
    err = cfg.project_path_error(t.project)
    if err:
        return f"test project {t.project!r} ({t.id}) {err}"
    root = Path(workdir).resolve()
    path = (Path(workdir) / t.project).resolve()
    if not path.is_relative_to(root):
        return f"test project {t.project} ({t.id}) resolves outside the worktree"
    if not path.is_file():
        return f"test project missing at head: {t.project} ({t.id})"
    return None


@dataclass
class _Phase:
    """One `dotnet test` invocation (or a batch of them) of a project; `run` is None when it was indeterminate."""

    code: int | None
    timed_out: bool
    why: str  # "", "exit code N", "timed out after Ns", "could not start: ..."
    run: TestRun | None
    unstartable: bool = False


@dataclass
class _Project:
    target: TestTarget
    name: str
    log: Path
    hard: str = ""  # failed without identified tests (crash, timeout, unparseable): the reason
    new: dict[str, str] = field(default_factory=dict)  # failing tests the author has to fix: name -> message
    flaky: list[str] = field(default_factory=list)
    preexisting: list[str] = field(default_factory=list)
    note: str = ""  # why identified failures were not (fully) triaged
    base_sha: str = ""

    @property
    def ok(self) -> bool:
        return not self.hard and not self.new

    def triage(self) -> str:
        parts = []
        if self.flaky:
            parts.append(f"{len(self.flaky)} flaky")
        if self.preexisting:
            parts.append(f"{len(self.preexisting)} pre-existing at base {self.base_sha[:12]}")
        return ", ".join(parts)

    def summary(self) -> str:
        if self.hard:
            return f"{self.name} ({self.hard})"
        extra = self.triage()
        if self.ok:
            return f"{self.name} ({extra})" if extra else self.name
        n, s = len(self.new), "s" if len(self.new) != 1 else ""
        head = f"{n} failed test{s}, {self.note}" if self.note else f"{n} new failure{s}"
        return f"{self.name} ({head}{'; ' + extra if extra else ''})"


def _name_block(title: str, names: Sequence[str]) -> list[str]:
    lines = [f"  {title} ({len(names)}):"]
    lines += [f"    {n[:NAME_CHARS]}" for n in names[:NAMES_SHOWN]]
    if len(names) > NAMES_SHOWN:
        lines.append(f"    (+{len(names) - NAMES_SHOWN} more)")
    return lines


def _tests_details(projects: Sequence[_Project]) -> str:
    """Human summary for the gate / PR: per project, new failures, flaky tests and pre-existing failures."""
    out: list[str] = []
    for p in projects:
        if p.hard:
            out.append(f"{p.name}: failed ({p.hard})")
            excerpt = _excerpt(p.log, p.name)
            if excerpt:
                out.append(excerpt[:DETAIL_CHARS])
            continue
        if p.ok and not p.flaky and not p.preexisting:
            continue
        out.append(f"{p.name}: {'passed' if p.ok else 'failed'}" + (f" ({p.note})" if p.note else ""))
        if p.new:
            out += _name_block("failing, not triaged" if p.note else "new failures", sorted(p.new))
        if p.flaky:
            out += _name_block("flaky, passed on retry", sorted(p.flaky))
        if p.preexisting:
            out += _name_block(f"pre-existing, also failing at base {p.base_sha[:12]}", sorted(p.preexisting))
    return "\n".join(out)[:TESTS_DETAIL_CHARS]


def _repair_details(projects: Sequence[_Project]) -> str:
    """What the author can act on: only new failures (and runs that failed without identifying any test)."""
    out: list[str] = []
    for p in projects:
        if p.hard:
            excerpt = _excerpt(p.log, p.name)
            out.append(f"[{p.name}] {p.hard}" + (f"\n{excerpt[:DETAIL_CHARS]}" if excerpt else ""))
        elif p.new:
            if p.note:
                out.append(f"[{p.name}] not triaged: {p.note}")
            for n in sorted(p.new)[:NAMES_SHOWN]:
                msg = p.new[n]
                out.append(f"[{p.name}] failed {n[:NAME_CHARS]}" + (f": {msg}" if msg else ""))
            if len(p.new) > NAMES_SHOWN:
                out.append(f"[{p.name}] (+{len(p.new) - NAMES_SHOWN} more failed tests)")
    return "\n".join(out)[:REPAIR_DETAIL_CHARS]


def checkout_baseline(repo_root: Path, sha: str, state_dir: Path, git: GitRunner = run_git) -> tuple[Path, bool]:
    """A detached worktree at exactly `sha` under `<state_dir>/baseline/<sha>`, reused when it is already there.
    Returns (path, created)."""
    if not is_sha(sha):
        raise WorktreeError(f"invalid base sha {sha!r}")
    sha = sha.lower()
    repo_root = Path(repo_root)
    path = Path(state_dir) / BASELINE_DIR / sha
    git(["worktree", "prune"], repo_root)
    existing = wt._find(repo_root, path, git)
    if existing is not None:
        if existing.get("HEAD", "").lower() == sha and "detached" in existing:
            return path, False
        wt.remove(path, repo_root=repo_root, git=git)
    elif path.exists() and any(path.iterdir()):
        raise WorktreeError(f"{path} exists and is not a registered worktree")
    path.parent.mkdir(parents=True, exist_ok=True)
    git(["worktree", "add", "--detach", str(path), sha], repo_root)
    actual = wt.head(path, git)
    if actual != sha:
        wt.remove(path, repo_root=repo_root, git=git)
        raise WorktreeError(f"baseline checkout at {actual}, expected {sha}")
    return path, True


def run_tests(
    workdir: Path,
    head: str,
    spec: TestsSpec,
    files: Sequence[str],
    prior: Sequence[CheckResult],
    runner: session.Runner | None = None,
    clock: Callable[[], float] = time.monotonic,
    *,
    state_dir: Path,
    sleep: Callable[[float], None] = time.sleep,
    head_reader: Callable[[Path], str] = git_head,
    env_source: dict[str, str] | None = None,
    base: str | None = None,
    repo_root: Path | None = None,
    build: CheckSpec | None = None,
    git: GitRunner = run_git,
) -> CheckResult:
    """The targeted-tests check: run the test projects `spec` maps `files` to, at exactly `head`, after the
    `prior` checks (the build) passed. Each project runs whole with `dotnet test --no-build`, from the worktree's
    repo-local SDK, writing a TRX report.

    Failed tests are triaged: re-run once at the head (passing now = flaky), then the ones still failing are run at
    the merge base of `base` and `head`, in a cached detached worktree built with the trusted `build` check
    (failing there too = pre-existing). Only the remaining (new) failures fail the check; anything indeterminate
    fails it. The outcome is cached per (head, selected project set, policy) like other checks."""
    if not is_sha(head):
        raise ChecksError(f"head must be a full commit sha, got {head!r}")
    head = head.lower()

    def result(ok: bool, reason: str, **kw: Any) -> CheckResult:
        return CheckResult(TESTS_ID, ok, head, kw.pop("exit_code", None), kw.pop("duration", 0.0),
                           kw.pop("log_path", None), reason=reason, **kw)

    selected, uncovered = spec.select(files)
    if uncovered:
        return result(False, f"no test target for {_short(uncovered)}")
    if not selected:
        return result(True, "no targeted tests selected", exit_code=0)
    blocked = [r.id for r in prior if not r.ok]
    if blocked:
        return result(False, f"not run: {', '.join(blocked)} did not pass", blocked=True)

    runner = runner or subprocess.Popen
    state_dir = Path(state_dir)
    out_dir = state_dir / CHECKS_DIR / head
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = out_dir / CACHE_FILE
    cache = _load_cache(cache_path)
    fingerprint = tests_fingerprint(selected, spec, base, build)
    cached = _from_cache(cache.get(TESTS_ID), TESTS_ID, fingerprint, head)
    if cached is not None:
        return cached

    def current() -> str:
        try:
            return head_reader(Path(workdir))
        except WorktreeError:
            return ""

    def moved(actual: str, log: Path | None = None) -> CheckResult:
        return result(False, f"head moved (worktree at {actual or '?'})", log_path=log)

    actual = current()
    if actual != head:
        return moved(actual)
    problems = [p for p in (_project_problem(workdir, t) for t in selected) if p]
    if problems:
        return result(False, "; ".join(problems))
    dotnet = Path(workdir) / DOTNET_DIR / DOTNET_EXE
    if not dotnet.is_file():
        return result(False, f"repo-local SDK {DOTNET_DIR}/{DOTNET_EXE} not found in the worktree (build.cmd restores it)")

    env = tests_env(workdir, env_source)

    def invoke(argv: list[str], cwd: Path, run_env: dict[str, str], log: Path, header: str,
               timeout: int) -> tuple[int | None, bool, str, bool]:
        """Append one run to `log`: (exit code, timed out, why, unstartable)."""
        with open(log, "ab") as f:
            f.write(f"# {header}: {argv}\n".encode("utf-8"))
            f.flush()
            try:
                proc = runner(argv, cwd=str(cwd), env=run_env, stdout=f, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, creationflags=session._creationflags())
            except OSError as e:
                return None, False, f"could not start: {e}", True
            code, timed_out = session.wait_bounded(proc, timeout, clock, sleep)
        why = f"timed out after {timeout}s" if timed_out else ("" if code == 0 else f"exit code {code}")
        return code, timed_out, why, False

    def phase(t: TestTarget, cwd: Path, run_env: dict[str, str], tag: str, label: str,
              methods: Sequence[str] = ()) -> _Phase:
        """Run `t` (whole, or only `methods`, batched) and identify its failed tests. Logs and TRX reports go to
        `<checks>/<head>/tests-<id><tag>.log` and `...-trx/`."""
        log = out_dir / f"{TESTS_ID}-{t.id}{tag}.log"
        trx_dir = out_dir / f"{TESTS_ID}-{t.id}{tag}-trx"
        log.write_bytes(b"")
        _reset_dir(trx_dir)
        batches = _batches(methods) if methods else [[]]
        codes: list[int | None] = []
        for i, batch in enumerate(batches):
            argv = tests_argv(cwd, t, trx_dir, batch, f"{t.id}{tag}-{i}.trx")
            code, timed_out, why, unstartable = invoke(argv, cwd, run_env, log, label, t.timeout)
            allowed = (0, MTP_TESTS_FAILED, MTP_ZERO_TESTS) if methods else (0, MTP_TESTS_FAILED)
            if timed_out or unstartable or code not in allowed:
                return _Phase(code, timed_out, why, None, unstartable)
            codes.append(code)
        logged = parse_log(log)
        run = parse_trx(trx_dir) or logged
        run.summary = logged.summary
        code = MTP_TESTS_FAILED if MTP_TESTS_FAILED in codes else (codes[-1] if codes else 0)
        if code == MTP_TESTS_FAILED:
            if not run.failed:
                return _Phase(code, False, f"exit code {code}: no failed tests identified", None)
            if run.summary is not None and run.summary > run.occurrences:
                return _Phase(code, False, f"exit code {code}: {run.summary} failed but only "
                                           f"{run.occurrences} identified", None)
        return _Phase(code, False, "" if code in (0, MTP_ZERO_TESTS) else f"exit code {code}", run)

    base_state: dict[str, Any] = {}  # merge base, baseline worktree and build outcome, shared by the projects

    def base_cache_path(sha: str) -> Path:
        (state_dir / BASELINE_DIR).mkdir(parents=True, exist_ok=True)
        return state_dir / BASELINE_DIR / f"{sha}.json"

    def ensure_build(base_wt: Path, sha: str, created: bool) -> str:
        """Build the baseline worktree with the trusted build check, unless a build of it is cached; "" when ok."""
        assert build is not None
        bcache = _load_cache(base_cache_path(sha))
        b = bcache.get("build")
        if not created and isinstance(b, dict) and b.get("ok") is True and b.get("fingerprint") == build.fingerprint():
            return ""
        log = state_dir / BASELINE_DIR / f"{sha}-build.log"
        log.write_bytes(b"")
        benv = session.scrub_env(env_source)
        benv["GIT_TERMINAL_PROMPT"] = "0"
        _, _, why, _ = invoke(list(build.argv), base_wt, benv, log, f"baseline build at {sha}", build.timeout)
        if why:
            return f"baseline indeterminate: build at base {sha[:12]} failed ({why}, see {log})"
        bcache["build"] = {"ok": True, "fingerprint": build.fingerprint()}
        _save_cache(base_cache_path(sha), bcache)
        return ""

    def baseline_failures(t: TestTarget, names: Sequence[str]) -> tuple[set[str], str, str]:
        """(of `names`, the ones that also fail at the merge base; why that is unknown, or ""; the merge base)."""
        if not base or not is_sha(base):
            return set(), "baseline indeterminate: no base commit", ""
        if "sha" not in base_state:
            try:
                sha = git(["merge-base", base.lower(), head], Path(workdir)).strip().lower()
            except WorktreeError as e:
                sha, base_state["error"] = "", f"baseline indeterminate: no merge base ({e})"
            if sha and not is_sha(sha):
                sha, base_state["error"] = "", f"baseline indeterminate: bad merge base {sha[:50]!r}"
            base_state["sha"] = sha
        sha = base_state["sha"]
        if not sha:
            return set(), base_state["error"], ""
        methods = sorted({filter_method(n) for n in names})
        key = hashlib.sha256(json.dumps([t.id, t.project, methods, TESTS_ARGV_VERSION]).encode()).hexdigest()
        hit = _load_cache(base_cache_path(sha)).get("runs", {})
        hit = hit.get(key) if isinstance(hit, dict) else None
        if isinstance(hit, dict) and isinstance(hit.get("failed"), list):
            return {str(n) for n in hit["failed"]}, "", sha
        if build is None:
            return set(), "baseline indeterminate: no trusted build check", sha
        if "wt" not in base_state:
            try:
                base_state["wt"], base_state["created"] = checkout_baseline(repo_root or workdir, sha, state_dir, git)
            except WorktreeError as e:
                base_state["wt"], base_state["wt_error"] = None, f"baseline indeterminate: checkout failed ({e})"
        base_wt: Path | None = base_state["wt"]
        if base_wt is None:
            return set(), base_state["wt_error"], sha
        if not (base_wt / t.project).is_file():
            return set(), "", sha  # the project is new: nothing can fail at base
        if "built" not in base_state:
            base_state["built"] = ensure_build(base_wt, sha, base_state["created"])
        if base_state["built"]:
            return set(), base_state["built"], sha
        if not (base_wt / DOTNET_DIR / DOTNET_EXE).is_file():
            return set(), f"baseline indeterminate: no {DOTNET_DIR}/{DOTNET_EXE} at base {sha[:12]}", sha
        ph = phase(t, base_wt, tests_env(base_wt, env_source), "-baseline", f"baseline {t.id} at {sha}", methods)
        try:
            at = wt.head(base_wt, git)
        except WorktreeError:
            at = ""
        if at != sha:
            return set(), f"baseline indeterminate: baseline worktree moved to {at or '?'}", sha
        if ph.run is None:
            bcache = _load_cache(base_cache_path(sha))
            bcache.pop("build", None)  # rebuild next time: the build may be incomplete
            _save_cache(base_cache_path(sha), bcache)
            return set(), f"baseline indeterminate: tests at base {sha[:12]} {ph.why}", sha
        failed = set(ph.run.failed) if ph.code == MTP_TESTS_FAILED else set()
        bcache = _load_cache(base_cache_path(sha))
        runs = bcache.get("runs") if isinstance(bcache.get("runs"), dict) else {}
        runs[key] = {"failed": sorted(failed)}
        bcache["runs"] = runs
        _save_cache(base_cache_path(sha), bcache)
        return failed, "", sha

    start = clock()
    projects: list[_Project] = []
    unstartable = False
    for t in selected:
        p = _Project(t, _project_name(t), out_dir / f"{TESTS_ID}-{t.id}.log")
        projects.append(p)
        first = phase(t, Path(workdir), env, "", f"targeted tests {t.id} at {head}")
        actual = current()
        if actual != head:
            return moved(actual, p.log)
        unstartable = unstartable or first.unstartable
        if first.run is None or first.code != MTP_TESTS_FAILED:
            if first.code != 0 or first.run is None:
                p.hard = first.why or f"exit code {first.code}"
            continue
        failing = dict(first.run.failed)
        if len(failing) > spec.max_retry:
            p.new, p.note = failing, f"{len(failing)} failed tests exceed max_retry {spec.max_retry}, not triaged"
            continue
        if spec.retry_failures:
            again = phase(t, Path(workdir), env, "-retry", f"retry {t.id} at {head}",
                          sorted({filter_method(n) for n in failing}))
            actual = current()
            if actual != head:
                return moved(actual, p.log)
            if again.run is not None:
                if again.run.source == "trx":
                    p.flaky = sorted(n for n in failing if n in again.run.passed and n not in again.run.failed)
                elif again.code == 0:
                    p.flaky = sorted(failing)
                for n in p.flaky:
                    failing.pop(n)
        if failing and spec.baseline:
            pre, why, base_sha = baseline_failures(t, sorted(failing))
            p.base_sha = base_sha
            if why:
                p.note = why
            else:
                p.preexisting = sorted(n for n in failing if n in pre)
                for n in p.preexisting:
                    failing.pop(n)
        elif failing:
            p.note = "baseline disabled"
        p.new = failing
    duration = clock() - start

    failed = [p for p in projects if not p.ok]
    passed = [p for p in projects if p.ok]
    details = _tests_details(projects)
    if failed:
        reason = "failed: " + ", ".join(p.summary() for p in failed)
        if passed:
            reason += "; passed: " + ", ".join(p.summary() for p in passed)
        r = result(False, reason, exit_code=None, duration=duration, log_path=failed[0].log, details=details,
                   repair_details=_repair_details(projects))
    else:
        r = result(True, "passed: " + ", ".join(p.summary() for p in passed), exit_code=0, duration=duration,
                   log_path=projects[-1].log, details=details)
    if not unstartable:
        entry = asdict(r)
        entry["log_path"] = str(r.log_path) if r.log_path else None
        entry["fingerprint"] = fingerprint
        cache[TESTS_ID] = entry
        _save_cache(cache_path, cache)
    return r
