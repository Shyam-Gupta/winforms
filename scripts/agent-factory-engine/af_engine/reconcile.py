"""Forge-backed reconcile for startup recovery (F12).

`reconcile(forge, job, intent)` re-reads the forge to decide whether the write
an intent describes happened: "done", "not-done" or "unknown". It never writes.
A read the forge cannot answer, or an intent missing what is needed to check
it, is "unknown", which parks the job.

Intent args, each falling back to the job record where one exists:
  claim / release : item (job.item), claimant (forge identity)
  publish         : branch (job.branch); with head, done only once the open change is at that head
  mark-ready      : change (job.change)
  merge           : change (job.change), head (job.head)
  close           : item (job.item)
  comment         : ref; the comment body carried `op_marker(op)` (op defaults to the intent id)
"""

from __future__ import annotations

from typing import Callable

from .forge import OP_MARKER, EngineForge, ForgeError, same_login
from .state import Intent, Job

DONE, NOT_DONE, UNKNOWN = "done", "not-done", "unknown"


def _arg(intent: Intent, key: str, fallback: object = None) -> str:
    value = intent.args.get(key, fallback)
    if value is None or value == "":
        raise KeyError(key)
    return str(value)


def reconcile(forge: EngineForge, job: Job, intent: Intent) -> str:
    try:
        return _reconcile(forge, job, intent)
    except (ForgeError, KeyError, ValueError):
        return UNKNOWN


def _reconcile(forge: EngineForge, job: Job, intent: Intent) -> str:
    op = intent.op
    if op in ("claim", "release"):
        item = _arg(intent, "item", job.item)
        claimant = intent.args.get("claimant") or forge.identity()
        holds = same_login(forge.owner(item), claimant)
        return (DONE if holds else NOT_DONE) if op == "claim" else (NOT_DONE if holds else DONE)
    if op == "publish":
        found = forge.find_change(_arg(intent, "branch", job.branch))
        head = intent.args.get("head")
        if found is None:
            return NOT_DONE
        if head:
            # A re-publish (repair round) is done only when the open change carries the new head.
            return DONE if found.state == "open" and found.head.lower() == str(head).lower() else NOT_DONE
        return DONE
    if op == "mark-ready":
        ch = forge.change(_arg(intent, "change", job.change))
        if ch.state == "merged" or (ch.state == "open" and not ch.draft):
            return DONE
        return NOT_DONE if ch.state == "open" else UNKNOWN
    if op == "merge":
        head = _arg(intent, "head", job.head)
        ch = forge.change(_arg(intent, "change", job.change))
        if ch.state == "merged":
            # Merged at another head is not our merge; a person must look.
            return DONE if ch.merged_head == head else UNKNOWN
        return NOT_DONE if ch.state == "open" else UNKNOWN
    if op == "close":
        return DONE if forge.item(_arg(intent, "item", job.item)).state == "closed" else NOT_DONE
    if op == "comment":
        op_id = _arg(intent, "op", intent.id)
        me = forge.identity()
        for c in forge.comments(_arg(intent, "ref")):
            if same_login(c.author, me) and any(m["op"] == op_id for m in OP_MARKER.finditer(c.body)):
                return DONE
        return NOT_DONE
    return UNKNOWN


def make_reconcile(forge: EngineForge) -> Callable[[Job, Intent], str]:
    """The `recovery.recover` callback bound to `forge`."""
    return lambda job, intent: reconcile(forge, job, intent)
