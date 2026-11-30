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
import subprocess
import time
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from . import config as cfg
from . import gate
from . import session
from .worktree import GitRunner, WorktreeError, head as git_head, is_sha, run_git

ENGINE_TOML = ".agent-factory/engine.toml"
CHECKS_DIR = "checks"
CACHE_FILE = "results.json"
TESTS_ID = cfg.TESTS_CHECK_ID
TESTS_ARGV_VERSION = "dotnet-test-project-no-build-v1"  # bump when the test command line changes
DOTNET_DIR = ".dotnet"
DOTNET_EXE = "dotnet.exe"
DETAIL_LINES = 20
DETAIL_CHARS = 1500
_FAILURE_LINE = re.compile(r"\b(failed|error|exception|assert)", re.IGNORECASE)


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
    details: str = ""  # bounded excerpt for the author's repair prompt (untrusted: it comes from the head's output)
    blocked: bool = False  # not run because an earlier check did not pass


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

    def select(self, files: Sequence[str]) -> tuple[list[TestTarget], list[str]]:
        """(targets to run, in config order; changed files under `require_for` that map to no target)."""
        norm = sorted({gate.normalize_path(f) for f in files if f})
        hit = lambda f, pats: any(gate.matches(f, p) for p in pats)  # noqa: E731
        selected = [t for t in self.targets if any(hit(f, t.paths) for f in norm)]
        uncovered = [f for f in norm if hit(f, self.require_for) and not hit(f, self.exempt)
                     and not any(hit(f, t.paths) for t in self.targets)]
        return selected, uncovered


def tests_fingerprint(selected: Sequence[TestTarget]) -> str:
    return hashlib.sha256(json.dumps([TESTS_ARGV_VERSION, [[t.id, t.project, t.timeout] for t in selected]])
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
                     d.exempt)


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


def tests_argv(workdir: Path, t: TestTarget) -> list[str]:
    # The repo's global.json selects Microsoft.Testing.Platform, whose `dotnet test` takes the project via --project.
    return [str(Path(workdir) / DOTNET_DIR / DOTNET_EXE), "test", "--project", t.project.replace("/", os.sep),
            "--no-build"]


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
) -> CheckResult:
    """The targeted-tests check: run the test projects `spec` maps `files` to, at exactly `head`, after the
    `prior` checks (the build) passed. Each project runs whole with `dotnet test --no-build`, from the worktree's
    repo-local SDK. The outcome is cached per (head, selected project set) like other checks."""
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
    out_dir = Path(state_dir) / CHECKS_DIR / head
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = out_dir / CACHE_FILE
    cache = _load_cache(cache_path)
    fingerprint = tests_fingerprint(selected)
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
    start = clock()
    passed: list[str] = []
    failed: list[tuple[str, Path, str]] = []
    first_failed_log: Path | None = None
    last_log: Path | None = None
    unstartable = False
    for t in selected:
        name = _project_name(t)
        log = out_dir / f"{TESTS_ID}-{t.id}.log"
        last_log = log
        argv = tests_argv(workdir, t)
        with open(log, "wb") as f:
            f.write(f"# targeted tests {t.id} at {head}: {argv}\n".encode("utf-8"))
            f.flush()
            try:
                proc = runner(argv, cwd=str(workdir), env=env, stdout=f, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, creationflags=session._creationflags())
            except OSError as e:
                code, timed_out, why = None, False, f"could not start: {e}"
                unstartable = True
            else:
                code, timed_out = session.wait_bounded(proc, t.timeout, clock, sleep)
                why = f"timed out after {t.timeout}s" if timed_out else f"exit code {code}"
        actual = current()
        if actual != head:
            return moved(actual, log)
        if code == 0 and not timed_out:
            passed.append(name)
        else:
            failed.append((name, log, why))
            first_failed_log = first_failed_log or log
    duration = clock() - start
    if failed:
        reason = "failed: " + ", ".join(f"{n} ({why})" for n, _, why in failed)
        if passed:
            reason += "; passed: " + ", ".join(passed)
        details = "\n".join(x for x in (_excerpt(log, n) for n, log, _ in failed) if x)[:DETAIL_CHARS]
        r = result(False, reason, exit_code=None, duration=duration, log_path=first_failed_log, details=details)
    else:
        r = result(True, "passed: " + ", ".join(passed), exit_code=0, duration=duration, log_path=last_log)
    if not unstartable:
        entry = asdict(r)
        entry["log_path"] = str(r.log_path) if r.log_path else None
        entry["fingerprint"] = fingerprint
        cache[TESTS_ID] = entry
        _save_cache(cache_path, cache)
    return r
