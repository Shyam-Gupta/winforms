"""`doctor`: check that this host and repository can run the engine."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config as cfg
from . import lock
from . import session
from .state import STATE_DIR

Runner = Callable[[list[str]], "tuple[int, str]"]


def run_command(argv: list[str]) -> tuple[int, str]:
    """Run an external command; never raises for a missing or failing command."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return 127, str(e)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


@dataclass(frozen=True)
class Host:
    """External effects doctor and the CLI depend on, injectable for tests."""

    run: Runner = run_command
    which: Callable[[str], str | None] = shutil.which
    python: tuple[int, int, int] = tuple(sys.version_info[:3])  # type: ignore[assignment]


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    remedy: str = ""


def _python(host: Host) -> Check:
    v = ".".join(map(str, host.python))
    return Check("python >= 3.11", host.python >= (3, 11), f"python {v}", "Install Python 3.11 or later.")


def _tool(host: Host, name: str, remedy: str) -> Check:
    path = host.which(name)
    return Check(f"{name} on PATH", path is not None, path or "not found", remedy)


def _gh_auth(host: Host) -> Check:
    if host.which("gh") is None:
        return Check("gh authenticated for github.com", False, "gh not found", "Install GitHub CLI first.")
    code, out = host.run(["gh", "auth", "status", "--hostname", "github.com"])
    first = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
    return Check(
        "gh authenticated for github.com",
        code == 0,
        "authenticated" if code == 0 else (first or f"exit {code}"),
        "Run: gh auth login --hostname github.com",
    )


def _config(root: Path) -> tuple[Check, cfg.EngineConfig | None]:
    try:
        c = cfg.load(root)
    except cfg.ConfigError as e:
        return Check("engine config valid", False, str(e), f"Fix {cfg.CONFIG_PATH} (see docs/factory/engine.md)."), None
    return Check("engine config valid", True, f"{cfg.CONFIG_PATH} (autonomy {c.autonomy.level})"), c


def _lock(root: Path) -> Check:
    name = "harness lock matches vendored files"
    remedy = f"Restore scripts/agent-factory from the pinned commit; never edit vendored files or {lock.LOCK_PATH}."
    try:
        r = lock.check(root)
    except lock.LockError as e:
        return Check(name, False, str(e), remedy)
    detail = f"sha256 {r.actual}" if r.ok else f"expected {r.expected}, computed {r.actual}"
    return Check(name, r.ok, detail, remedy)


def _state_writable(root: Path) -> Check:
    d = Path(root) / STATE_DIR
    probe = d / f".doctor-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"ok")
        probe.unlink()
    except OSError as e:
        return Check("state dir writable", False, f"{d}: {e}", f"Make {d} writable by this user.")
    return Check("state dir writable", True, str(d))


def _allowlist(c: cfg.EngineConfig | None) -> Check:
    name = "forge url in write allowlist"
    if c is None:
        return Check(name, False, "config not loaded", "Fix the engine config first.")
    reason = c.forge.write_refusal()
    return Check(
        name,
        reason is None,
        reason or c.forge.url,
        f"Set [forge] url to an allowed fork (default {cfg.DEFAULT_ALLOW[0]}); {cfg.UPSTREAM_URL} is always refused.",
    )


def _copilot_flags(host: Host) -> Check:
    name = "copilot supports required flags"
    remedy = "Update Copilot CLI (npm install -g @github/copilot@latest); the engine needs every flag it passes."
    if host.which("copilot") is None:
        return Check(name, False, "copilot not found", remedy)
    code, out = host.run(["copilot", "--help"])
    if code != 0:
        return Check(name, False, f"copilot --help exited {code}", remedy)
    missing = session.missing_flags(out)
    return Check(name, not missing, "missing " + ", ".join(missing) if missing else "all present", remedy)


def _fork_remote(root: Path, host: Host, c: cfg.EngineConfig | None) -> Check:
    name = "fork remote matches forge url"
    if c is None:
        return Check(name, False, "config not loaded", "Fix the engine config first.")
    remote = c.forge.remote
    remedy = f"Run: git remote add {remote} {c.forge.url}.git (or set [forge] remote); fetch and push URLs must match."
    if host.which("git") is None:
        return Check(name, False, "git not found", remedy)
    want = cfg.normalize_url(c.forge.url)
    for kind in ([], ["--push"]):
        code, out = host.run(["git", "-C", str(root), "remote", "get-url", "--all", *kind, remote])
        urls = [u.strip() for u in out.splitlines() if u.strip()]
        if code != 0 or not urls:
            return Check(name, False, f"git remote {remote!r} not found", remedy)
        wrong = [u for u in urls if cfg.normalize_url(u) != want]
        if wrong:
            return Check(name, False, f"remote {remote!r} {'push' if kind else 'fetch'} URL {wrong[0]}", remedy)
    return Check(name, True, f"{remote} -> {c.forge.url}")


def run_checks(root: Path, host: Host) -> list[Check]:
    config_check, c = _config(root)
    return [
        _python(host),
        _tool(host, "git", "Install Git for Windows and add it to PATH."),
        _tool(host, "gh", "Install GitHub CLI (winget install GitHub.cli)."),
        _gh_auth(host),
        _tool(host, "copilot", "Install Copilot CLI (npm install -g @github/copilot)."),
        _copilot_flags(host),
        config_check,
        _lock(root),
        _state_writable(root),
        _allowlist(c),
        _fork_remote(root, host, c),
    ]
