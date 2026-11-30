"""Command line: `python -m af_engine --root <repo> <command>`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TextIO

from . import config as cfg
from .doctor import Host, run_checks
from .lease import Lease, LeaseHeld
from .recovery import recover
from .state import Intent, Job, StateError, StateStore, Unreadable

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_NOT_IMPLEMENTED = 3

STOP_REASON = "stopped by operator"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="af_engine", description="Agent factory claim/review/merge engine.")
    p.add_argument("--root", required=True, type=Path, help="repository root")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("cycle", help="one pass: recover, advance jobs, admit new work")
    sub.add_parser("run", help="repeat cycles")
    sub.add_parser("status", help="list jobs")
    for name, text in (("stop", "park a job for a person"), ("resume", "unpark a job")):
        sp = sub.add_parser(name, help=text)
        sp.add_argument("job")
    sub.add_parser("doctor", help="check host and repository prerequisites")
    return p


def _unknown_reconcile(job: Job, intent: Intent) -> str:
    # Forge reconciliation arrives with E2. Until then nothing can be confirmed, so fail closed.
    return "unknown"


def main(argv: list[str] | None = None, host: Host | None = None, out: TextIO | None = None) -> int:
    out = out or sys.stdout
    host = host or Host()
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
    try:
        with Lease(store.dir):
            if args.command in ("cycle", "run"):
                return _cycle(root, store, out)
            return _set_parked(store, args.job, stop=args.command == "stop", out=out)
    except LeaseHeld as e:
        print(f"error: {e}", file=out)
        return EXIT_FAIL


def _doctor(root: Path, host: Host, out: TextIO) -> int:
    checks = run_checks(root, host)
    for c in checks:
        print(f"[{'ok' if c.ok else 'FAIL'}] {c.name}: {c.detail}", file=out)
        if not c.ok and c.remedy:
            print(f"       fix: {c.remedy}", file=out)
    failed = sum(not c.ok for c in checks)
    print(f"doctor: {len(checks) - failed} ok, {failed} failed", file=out)
    return EXIT_OK if failed == 0 else EXIT_FAIL


def _cycle(root: Path, store: StateStore, out: TextIO) -> int:
    try:
        c = cfg.load(root)
    except cfg.ConfigError as e:
        print(f"error: {e}", file=out)
        return EXIT_USAGE
    if c.halt:
        print("halt = true in engine config: doing nothing", file=out)
        return EXIT_OK
    store.ensure()
    report = recover(store, _unknown_reconcile)
    print(
        f"recovery: {len(report.done)} done, {len(report.not_done)} not done, "
        f"{len(report.parked)} parked, {len(report.unreadable)} unreadable",
        file=out,
    )
    if store.blocks_new_work():
        print("new work blocked: unreadable job record(s); fix or remove them (see status)", file=out)
    if c.paused:
        print("paused = true in engine config: no new work", file=out)
    print("loop not implemented yet (E6): no jobs advanced or admitted", file=out)
    return EXIT_NOT_IMPLEMENTED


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
