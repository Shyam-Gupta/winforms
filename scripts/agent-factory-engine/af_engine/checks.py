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

from . import session
from .worktree import WorktreeError, head as git_head, is_sha, run_git

ENGINE_TOML = ".agent-factory/engine.toml"
CHECKS_DIR = "checks"
CACHE_FILE = "results.json"
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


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


# --- trusted definitions ----------------------------------------------------------------------------------------


def git_show_base(repo_root: Path, base_sha: str) -> str | None:
    """`.agent-factory/engine.toml` as it is at `base_sha`, or None when that commit has no such file."""
    listing = run_git(["ls-tree", "--name-only", base_sha, "--", ENGINE_TOML], Path(repo_root))
    if not listing.strip():
        return None
    return run_git(["show", f"{base_sha}:{ENGINE_TOML}"], Path(repo_root))


def trusted_specs(
    repo_root: Path,
    base_sha: str,
    loader: Callable[[Path, str], str | None] = git_show_base,
) -> list[CheckSpec]:
    """Parse `[[checks]]` from the base commit's engine.toml; absent file or table means the default build check.

    An invalid definition is an error, not a silent fallback.
    """
    if not is_sha(base_sha):
        raise ChecksError(f"base must be a full commit sha, got {base_sha!r}")
    try:
        text = loader(Path(repo_root), base_sha.lower())
    except WorktreeError as e:
        raise ChecksError(f"cannot read {ENGINE_TOML} at {base_sha}: {e}") from None
    if text is None:
        return list(DEFAULT_SPECS)
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ChecksError(f"{ENGINE_TOML}@{base_sha[:12]}: invalid TOML: {e}") from None
    raw = data.get("checks")
    if raw is None:
        return list(DEFAULT_SPECS)
    where = f"{ENGINE_TOML}@{base_sha[:12]}: checks"
    if not isinstance(raw, list) or not raw:
        raise ChecksError(f"{where} must be a non-empty array of tables")
    specs: list[CheckSpec] = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ChecksError(f"{where}[{i}] must be a table")
        unknown = sorted(set(entry) - {"id", "run", "timeout"})
        if unknown:
            raise ChecksError(f"{where}[{i}]: unknown key(s) {', '.join(unknown)}")
        cid, argv, timeout = entry.get("id"), entry.get("run"), entry.get("timeout", 3600)
        if not isinstance(cid, str) or not _ID.match(cid):
            raise ChecksError(f"{where}[{i}].id must match {_ID.pattern}")
        if cid in {s.id for s in specs}:
            raise ChecksError(f"{where}: duplicate id {cid!r}")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
            raise ChecksError(f"{where}[{i}].run must be a non-empty list of non-empty strings")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
            raise ChecksError(f"{where}[{i}].timeout must be an integer >= 1")
        specs.append(CheckSpec(cid, tuple(argv), timeout))
    return specs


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


def _from_cache(entry: Any, spec: CheckSpec, head: str) -> CheckResult | None:
    if not isinstance(entry, dict) or entry.get("fingerprint") != spec.fingerprint() or entry.get("head") != head:
        return None
    try:
        return CheckResult(
            id=spec.id,
            ok=bool(entry["ok"]),
            head=head,
            exit_code=entry["exit_code"],
            duration=float(entry["duration"]),
            log_path=Path(entry["log_path"]) if entry.get("log_path") else None,
            timed_out=bool(entry.get("timed_out", False)),
            reason=str(entry.get("reason", "")),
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
        cached = _from_cache(cache.get(spec.id), spec, head)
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
