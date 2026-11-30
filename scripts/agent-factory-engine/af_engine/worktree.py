"""Job worktrees: one fresh git worktree per job, and detached read-only checkouts for reviewers.

Worktrees live under `<repo>/.factory/worktrees` (git-ignored) unless a work root is given. All git calls go
through an injectable runner so tests and the loop emulator can replace it.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Callable, Sequence

WORK_DIR = Path(".factory") / "worktrees"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SHA = re.compile(r"^[0-9a-fA-F]{40}([0-9a-fA-F]{24})?$")

# (args, cwd) -> stdout. Raises WorktreeError on a non-zero exit.
GitRunner = Callable[[Sequence[str], Path], str]


class WorktreeError(Exception):
    """A worktree operation failed."""


def run_git(args: Sequence[str], cwd: Path) -> str:
    try:
        p = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
        )
    except OSError as e:
        raise WorktreeError(f"git {' '.join(args)}: {e}") from None
    if p.returncode != 0:
        raise WorktreeError(f"git {' '.join(args)} failed ({p.returncode}): {p.stderr.strip()}")
    return p.stdout


def default_work_root(repo_root: Path) -> Path:
    return Path(repo_root) / WORK_DIR


def is_sha(value: str) -> bool:
    return bool(_SHA.match(value or ""))


def _check_name(kind: str, value: str) -> None:
    if not _NAME.match(value or ""):
        raise WorktreeError(f"invalid {kind} {value!r}")


def _check_ref(kind: str, value: str) -> None:
    # Refuse anything git could read as an option, and anything outside plain ref syntax.
    if not value or value.startswith("-") or any(c in value for c in " \t\r\n~^:?*[\\") or ".." in value:
        raise WorktreeError(f"invalid {kind} {value!r}")


def _same(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def list_worktrees(repo_root: Path, git: GitRunner = run_git) -> list[dict[str, str]]:
    """Parse `git worktree list --porcelain` into dicts with `worktree`, `HEAD`, `branch`, `detached`."""
    entries: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for line in git(["worktree", "list", "--porcelain"], Path(repo_root)).splitlines():
        if not line.strip():
            if cur:
                entries.append(cur)
            cur = {}
            continue
        key, _, value = line.partition(" ")
        cur[key] = value
    if cur:
        entries.append(cur)
    return entries


def _find(repo_root: Path, path: Path, git: GitRunner) -> dict[str, str] | None:
    for e in list_worktrees(repo_root, git):
        if "worktree" in e and _same(Path(e["worktree"]), path):
            return e
    return None


def create(
    repo_root: Path,
    job_id: str,
    base_ref: str,
    branch: str,
    work_root: Path | None = None,
    git: GitRunner = run_git,
) -> Path:
    """Create (or reuse) the job's worktree at `<work_root>/<job_id>` on `branch`, branched from `base_ref`.

    Idempotent: an existing worktree at that path on the same branch is returned as is; an existing branch with
    no worktree is checked out again (recovery after a crash). A path on another branch is an error.
    """
    repo_root = Path(repo_root)
    _check_name("job id", job_id)
    _check_ref("branch", branch)
    _check_ref("base ref", base_ref)
    path = (Path(work_root) if work_root else default_work_root(repo_root)) / job_id
    git(["worktree", "prune"], repo_root)
    existing = _find(repo_root, path, git)
    if existing is not None:
        if existing.get("branch") != f"refs/heads/{branch}":
            raise WorktreeError(f"{path} is a worktree for {existing.get('branch') or 'a detached HEAD'}, not {branch}")
        return path
    if path.exists() and any(path.iterdir()):
        raise WorktreeError(f"{path} exists and is not a registered worktree")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo_root)
        branch_exists = True
    except WorktreeError:
        branch_exists = False
    if branch_exists:
        git(["worktree", "add", str(path), branch], repo_root)
    else:
        git(["worktree", "add", "-b", branch, str(path), base_ref], repo_root)
    return path


def checkout_readonly(
    repo_root: Path,
    head_sha: str,
    work_root: Path | None = None,
    git: GitRunner = run_git,
    readonly: bool = True,
) -> Path:
    """A detached worktree at exactly `head_sha` for a reviewer, in its own directory.

    Files are marked read-only (best effort: an agent with a shell can undo it; the review reads only the head SHA
    it was given, so local edits cannot change what is judged).
    """
    repo_root = Path(repo_root)
    if not is_sha(head_sha):
        raise WorktreeError(f"invalid head sha {head_sha!r}")
    sha = head_sha.lower()
    path = (Path(work_root) if work_root else default_work_root(repo_root)) / f"review-{sha[:12]}"
    git(["worktree", "prune"], repo_root)
    existing = _find(repo_root, path, git)
    if existing is not None:
        if existing.get("HEAD", "").lower() == sha and "detached" in existing:
            return path
        remove(path, repo_root=repo_root, git=git)
    path.parent.mkdir(parents=True, exist_ok=True)
    git(["worktree", "add", "--detach", str(path), sha], repo_root)
    actual = head(path, git)
    if actual != sha:
        remove(path, repo_root=repo_root, git=git)
        raise WorktreeError(f"review checkout at {actual}, expected {sha}")
    if readonly:
        _set_readonly(path, True)
    return path


def head(path: Path, git: GitRunner = run_git) -> str:
    return git(["rev-parse", "HEAD"], Path(path)).strip().lower()


def commits_since(path: Path, base: str, git: GitRunner = run_git) -> list[str]:
    """Commits reachable from HEAD but not from `base`, oldest first."""
    _check_ref("base", base)
    out = git(["rev-list", "--reverse", f"{base}..HEAD"], Path(path))
    return [line.strip().lower() for line in out.splitlines() if line.strip()]


def remove(path: Path, repo_root: Path | None = None, git: GitRunner = run_git) -> None:
    """Remove a worktree (forcefully: job worktrees hold no work the engine has not already captured)."""
    path = Path(path)
    if repo_root is None:
        if not path.exists():
            return
        common = git(["rev-parse", "--path-format=absolute", "--git-common-dir"], path).strip()
        repo_root = Path(common).parent
    if path.exists():
        _set_readonly(path, False)
    if _find(Path(repo_root), path, git) is not None:
        git(["worktree", "remove", "--force", str(path)], Path(repo_root))
    git(["worktree", "prune"], Path(repo_root))


def _set_readonly(root: Path, readonly: bool) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        if ".git" in dirnames:
            dirnames.remove(".git")
        for name in filenames:
            p = os.path.join(dirpath, name)
            if os.path.basename(p) == ".git":
                continue
            try:
                mode = os.stat(p).st_mode
                os.chmod(p, (mode & ~stat.S_IWRITE) if readonly else (mode | stat.S_IWRITE))
            except OSError:
                pass
