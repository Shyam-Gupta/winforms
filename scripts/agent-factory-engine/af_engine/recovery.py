"""Startup recovery: reconcile every pending intent before any new work (F12).

`reconcile(job, intent)` asks the forge whether the intended write happened and
returns "done", "not-done" or "unknown". Anything else, including an exception,
counts as "unknown", and an unknown outcome parks the job rather than guessing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from .state import STAGES, Intent, Job, StateStore, Unreadable

Outcome = str
Reconcile = Callable[[Job, Intent], Outcome]
OUTCOMES = ("done", "not-done", "unknown")
RECOVERY_PREFIX = "recovery: "

# Stage a job moves to once the forge confirms the intent's write happened. An intent's `next` arg, when it
# names a stage, takes precedence: the loop records where the job goes after each write.
ADVANCE: dict[str, str] = {
    "claim": "fix",
    "publish": "test",
    "mark-ready": "ready",
    "merge": "close",
    "close": "done",
    "release": "released",
    "comment": "waiting",
}


def next_stage(intent: Intent) -> str | None:
    nxt = intent.args.get("next")
    if isinstance(nxt, str) and nxt in STAGES:
        return nxt
    return ADVANCE.get(intent.op)


@dataclass
class RecoveryReport:
    done: list[str] = field(default_factory=list)
    not_done: list[str] = field(default_factory=list)
    parked: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.parked and not self.unreadable


def recover(store: StateStore, reconcile: Reconcile) -> RecoveryReport:
    report = RecoveryReport()
    for job in store.load_all():
        if isinstance(job, Unreadable):
            report.unreadable.append(job.id)
            store.log("recovery.unreadable", job=job.id, error=job.error)
            continue
        if job.intent is None:
            continue
        intent = job.intent
        try:
            outcome = reconcile(job, intent)
        except Exception as e:  # one job's trouble stays with that job
            outcome = "unknown"
            detail = f"reconcile failed: {type(e).__name__}: {e}"
        else:
            detail = "forge could not confirm the outcome"
            if outcome not in OUTCOMES:
                detail = f"reconcile returned {outcome!r}"
                outcome = "unknown"
        store.log("recovery.reconciled", job=job.id, intent=intent.id, op=intent.op, outcome=outcome)

        if outcome == "unknown":
            reason = f"{RECOVERY_PREFIX}{intent.op} intent {intent.id} unresolved ({detail})"
            if job.parked is None or job.parked.kind == "auto":
                store.park(job, reason, "auto")
            report.parked.append(job.id)
            continue

        if outcome == "done":
            nxt = next_stage(intent)
            store.finish_intent(job, outcome, stage=nxt)
            if nxt is None:
                store.park(job, f"{RECOVERY_PREFIX}unknown op {intent.op!r} completed; needs a person", "human")
                report.parked.append(job.id)
                continue
            report.done.append(job.id)
        else:
            store.finish_intent(job, outcome)
            report.not_done.append(job.id)
        if job.parked is not None and job.parked.kind == "auto" and job.parked.reason.startswith(RECOVERY_PREFIX):
            store.unpark(job, f"intent {intent.id} reconciled as {outcome}")
    return report
