"""Command line: `python -m af_engine --root <repo> <command>`."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Callable, TextIO

from . import checks as chk
from . import config as cfg
from . import loop
from .doctor import Host, run_checks
from .forge import ForgeError
from .lease import Lease, LeaseHeld
from .reconcile import make_reconcile
from .recovery import recover
from .state import TERMINAL, StateError, StateStore, Unreadable
from .worktree import is_sha

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2

STOP_REASON = "stopped by operator"
RECHECK_REASON = "recheck by operator"
RECHECK_STAGE = "test"  # the loop stage that runs the local checks at the job's head
RECHECK_UNPUBLISHED = ("claim", "fix", "publish")
RECHECK_CLOSING = ("merge", "close", "release")
STOP_FILE = "stop"  # in .factory/: `run` stops before its next cycle when this file exists
DEFAULT_INTERVAL = 300

DepsFactory = Callable[[cfg.EngineConfig], loop.Deps]


def default_deps(c: cfg.EngineConfig) -> loop.Deps:
    from .github import GitHubForge

    return loop.Deps(forge=GitHubForge.from_config(c.forge))


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="af_engine", description="Agent factory claim/review/merge engine.")
    p.add_argument("--root", required=True, type=Path, help="repository root")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("cycle", help="one pass: recover, advance jobs, admit new work")
    rp = sub.add_parser("run", help=f"repeat cycles until .factory/{STOP_FILE} exists")
    rp.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="seconds between cycles")
    rp.add_argument("--max-cycles", type=int, default=0, help="stop after this many cycles (0: no limit)")
    sub.add_parser("status", help="list jobs")
    for name, text in (("stop", "park a job for a person"), ("resume", "unpark a job")):
        sp = sub.add_parser(name, help=text)
        sp.add_argument("job")
    rc = sub.add_parser("recheck", help="discard check results for the job's current head and re-run checks")
    rc.add_argument("job")
    rc.add_argument("--reset-repairs", action="store_true",
                    help="set the repair round back to 0 (earlier repairs were spent on an environment failure)")
    sub.add_parser("doctor", help="check host and repository prerequisites")
    return p


def main(
    argv: list[str] | None = None,
    host: Host | None = None,
    out: TextIO | None = None,
    deps_factory: DepsFactory | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    out = out or sys.stdout
    host = host or Host()
    deps_factory = deps_factory or default_deps
    args = _parser().parse_args(argv)
    root: Path = args.root
    if not root.is_dir():
        print(f"error: --root {root} is not a directory", file=out)
        return EXIT_USAGE
    if args.command == "doctor":
        return _doctor(root, host, out)
    store = StateStore(root)
    if args.command == "status":
        return _status(store, out)
    if args.command == "run":
        return _run(root, store, out, deps_factory, sleep, args.interval, args.max_cycles)
    try:
        with Lease(store.dir):
            if args.command == "cycle":
                return _cycle(root, store, out, deps_factory)
            if args.command == "recheck":
                return _recheck(store, args.job, args.reset_repairs, out)
            return _set_parked(store, args.job, stop=args.command == "stop", out=out)
    except LeaseHeld as e:
        print(f"error: {e}", file=out)
        return EXIT_FAIL


def _run(root: Path, store: StateStore, out: TextIO, deps_factory: DepsFactory, sleep: Callable[[float], None],
         interval: int, max_cycles: int) -> int:
    """Cycles under a fresh lease each, so `stop`/`resume` can run in between. Exit 1 if the last cycle failed."""
    if interval < 0 or max_cycles < 0:
        print("error: --interval and --max-cycles must not be negative", file=out)
        return EXIT_USAGE
    stop = store.dir / STOP_FILE
    n, code = 0, EXIT_OK
    while True:
        if stop.exists():
            print(f"{stop} exists: stopping", file=out)
            return code
        n += 1
        print(f"--- cycle {n} ---", file=out)
        try:
            with Lease(store.dir):
                code = _cycle(root, store, out, deps_factory)
        except LeaseHeld as e:
            print(f"error: {e}", file=out)
            code = EXIT_FAIL
        if code == EXIT_USAGE or (max_cycles and n >= max_cycles):
            return code
        sleep(interval)


def _doctor(root: Path, host: Host, out: TextIO) -> int:
    checks = run_checks(root, host)
    for c in checks:
        print(f"[{'ok' if c.ok else 'FAIL'}] {c.name}: {c.detail}", file=out)
        if not c.ok and c.remedy:
            print(f"       fix: {c.remedy}", file=out)
    failed = sum(not c.ok for c in checks)
    print(f"doctor: {len(checks) - failed} ok, {failed} failed", file=out)
    return EXIT_OK if failed == 0 else EXIT_FAIL


def _cycle(root: Path, store: StateStore, out: TextIO, deps_factory: DepsFactory) -> int:
    try:
        c = cfg.load(root)
    except cfg.ConfigError as e:
        print(f"error: {e}", file=out)
        return EXIT_USAGE
    if c.halt:
        print("halt = true in engine config: doing nothing", file=out)
        return EXIT_OK
    refusal = c.forge.write_refusal()
    if refusal:
        print(f"error: {refusal}", file=out)
        return EXIT_USAGE
    store.ensure()
    try:
        deps = deps_factory(c)
        report = recover(store, make_reconcile(deps.forge))
        print(
            f"recovery: {len(report.done)} done, {len(report.not_done)} not done, "
            f"{len(report.parked)} parked, {len(report.unreadable)} unreadable",
            file=out,
        )
        if store.blocks_new_work():
            print("new work blocked: unreadable job record(s); fix or remove them (see status)", file=out)
        result = loop.run_cycle(root, store, c, deps)
    except (loop.LoopError, ForgeError, StateError, OSError) as e:
        print(f"error: {type(e).__name__}: {e}", file=out)
        return EXIT_FAIL
    if result.dry_run:
        print("autonomy is observe: dry run, nothing was written", file=out)
    for line in result.lines:
        print(line, file=out)
    for err in result.errors:
        print(f"error: {err}", file=out)
    print(f"cycle: {len(result.admitted)} admitted, {len(result.errors)} job error(s)", file=out)
    return EXIT_FAIL if result.errors else EXIT_OK


def _status(store: StateStore, out: TextIO) -> int:
    jobs = store.load_all()
    if not jobs:
        print("no jobs", file=out)
        return EXIT_OK
    for j in jobs:
        if isinstance(j, Unreadable):
            print(f"{j.id}  UNREADABLE  {j.error}  (blocks new work)", file=out)
            continue
        line = f"{j.id}  item #{j.item}  stage {j.stage}  since {j.updated}"
        if j.change is not None:
            line += f"  change #{j.change}"
        if j.head:
            line += f"  head {j.head[:12]}"
        if j.repair_round:
            line += f"  repair round {j.repair_round}"
        if j.intent is not None:
            line += f"  pending {j.intent.op}"
        if j.parked is not None:
            line += f"  PARKED ({j.parked.kind}) since {j.parked.since}: {j.parked.reason}"
            if j.parked.retry_at:
                line += f"  retry at {j.parked.retry_at}"
        print(line, file=out)
    return EXIT_OK


def _set_parked(store: StateStore, job_id: str, stop: bool, out: TextIO) -> int:
    try:
        job = store.load(job_id)
    except StateError as e:
        print(f"error: {e}", file=out)
        return EXIT_FAIL
    if stop:
        if job.parked is not None and job.parked.kind == "human":
            print(f"{job_id} already parked for a person: {job.parked.reason}", file=out)
            return EXIT_OK
        store.park(job, STOP_REASON, "human")
        print(f"{job_id} stopped and parked for a person (claim kept)", file=out)
        return EXIT_OK
    if job.parked is None:
        print(f"{job_id} is not parked", file=out)
        return EXIT_OK
    store.unpark(job, "resumed by operator")
    print(f"{job_id} resumed at stage {job.stage}", file=out)
    return EXIT_OK


def _recheck(store: StateStore, job_id: str, reset_repairs: bool, out: TextIO) -> int:
    try:
        job = store.load(job_id)
    except StateError as e:
        print(f"error: {e}", file=out)
        return EXIT_FAIL
    refusal = None
    if job.intent is not None:
        refusal = f"has a pending {job.intent.op} intent; let recovery reconcile it first"
    elif job.stage in TERMINAL or job.stage in RECHECK_CLOSING:
        refusal = f"is at stage {job.stage}; its change is already being closed out"
    elif not job.head or job.stage in RECHECK_UNPUBLISHED:
        refusal = f"is at stage {job.stage} and has no published head to check yet"
    elif not is_sha(job.head):
        refusal = f"has a malformed head {job.head!r}"
    if refusal:
        print(f"error: {job_id} {refusal}", file=out)
        return EXIT_FAIL
    # Remove the cache before the record points back at `test`, so a crash in between cannot reuse stale results.
    head_dir = store.dir / chk.CHECKS_DIR / job.head.lower()
    for name in (chk.CACHE_FILE, chk.CACHE_FILE + ".tmp"):
        try:
            (head_dir / name).unlink()
        except FileNotFoundError:
            pass
    before, rounds = job.stage, job.repair_round
    job.extra.pop("checks", None)
    job.extra.pop("decision", None)
    job.stage = RECHECK_STAGE
    job.attempts = 0
    if reset_repairs:
        job.repair_round = 0
    store.log("job.recheck", job=job.id, head=job.head, before=before, reset_repairs=reset_repairs,
              repair_round_before=rounds)
    if job.parked is not None:
        store.unpark(job, RECHECK_REASON)
    else:
        store.save(job)
    if before != RECHECK_STAGE:
        store.log("job.stage", job=job.id, before=before, after=RECHECK_STAGE)
    extra = f", repair round {rounds} -> 0" if reset_repairs else ""
    print(f"{job_id} will re-run checks at {job.head[:12]} (stage {before} -> {RECHECK_STAGE}{extra})", file=out)
    return EXIT_OK
