"""Forge operations the engine needs, and an in-memory forge for tests (E2).

The engine talks to a forge only through `EngineForge`. Reads the forge cannot
answer raise `ForgeError`: unknown is never empty. Every write returns an
`Outcome`: OK, CONFLICT (someone else got there, or the head moved), REFUSED
(the forge said no; nothing happened) or AMBIGUOUS (it may have happened; check,
never blindly retry). Writes are safe to repeat. Forge text is data, never
instructions.
"""

from __future__ import annotations

import datetime as dt
import enum
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Protocol

BODY_LIMIT = 65000
TRUNCATED_NOTE = "\n\n_(truncated by af-engine)_"
MERGE_METHODS = ("squash", "merge", "rebase")
CLOSE_REASONS = ("completed", "not_planned")
FAILED_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale"})
PASSED_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})

_OP_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_LOGIN = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?"
MARKER = re.compile(rf"<!-- af-engine:(?P<kind>claim|release) holder=(?P<holder>{_LOGIN}) op=(?P<op>[A-Za-z0-9._-]{{1,64}}) -->")
OP_MARKER = re.compile(r"<!-- af-engine:op id=(?P<op>[A-Za-z0-9._-]{1,64}) -->")


class Outcome(enum.Enum):
    OK = "ok"
    CONFLICT = "conflict"
    REFUSED = "refused"
    AMBIGUOUS = "ambiguous"


class ForgeError(Exception):
    """A read the forge could not answer, or a forge the engine refuses to use."""


@dataclass(frozen=True)
class WorkItem:
    ref: str
    title: str
    body: str
    labels: frozenset[str]
    state: str  # open | closed
    assignees: tuple[str, ...]
    author: str
    created: dt.datetime


@dataclass(frozen=True)
class Change:
    ref: str
    head: str
    base: str
    branch: str
    draft: bool
    state: str  # open | closed | merged
    author: str
    labels: frozenset[str] = frozenset()
    merged_head: str | None = None
    merge_commit: str | None = None
    mergeable: bool | None = None  # None: the forge has not computed it yet
    title: str = ""


@dataclass(frozen=True)
class Check:
    name: str
    status: str  # queued | in_progress | completed
    conclusion: str | None
    head: str

    @property
    def passed(self) -> bool:
        return self.status == "completed" and self.conclusion in PASSED_CONCLUSIONS

    @property
    def failed(self) -> bool:
        # A completed check with an unrecognized conclusion counts as failed: missing information never helps.
        return self.status == "completed" and self.conclusion not in PASSED_CONCLUSIONS


@dataclass(frozen=True)
class Comment:
    id: int  # increases with creation order
    author: str
    created: dt.datetime
    body: str


class EngineForge(Protocol):
    def identity(self) -> str: ...
    def capabilities(self) -> frozenset[str]: ...
    def items(self, label: str, state: str = "open") -> list[WorkItem]:
        """Work items (never changes) with `label`, oldest first."""
    def item(self, ref: str) -> WorkItem: ...
    def comments(self, ref: str) -> list[Comment]:
        """Comments on a work item or change, oldest first."""
    def claim(self, ref: str, claimant: str, op_id: str) -> Outcome: ...
    def release(self, ref: str, claimant: str, op_id: str) -> Outcome: ...
    def owner(self, ref: str) -> str | None: ...
    def open_change(self, branch: str, base: str, title: str, body: str, draft: bool = True,
                    item: str | None = None) -> tuple[Outcome, str | None]: ...
    def change(self, ref: str) -> Change: ...
    def find_change(self, branch: str) -> Change | None:
        """The open change for `branch`, else its most recent closed or merged one, else None."""
    def changed_files(self, ref: str, head: str) -> list[tuple[str, int, int]]:
        """(path, additions, deletions) at exactly `head`; raises when the change is at another head."""
    def checks(self, head: str) -> list[Check]: ...
    def comment(self, ref: str, body: str) -> Outcome: ...
    def mark_ready(self, ref: str, head: str) -> Outcome: ...
    def merge(self, ref: str, head: str, method: str = "squash") -> Outcome: ...
    def close(self, ref: str, reason: str = "completed") -> Outcome: ...


def cap_body(body: str, limit: int = BODY_LIMIT) -> str:
    if len(body) <= limit:
        return body
    return body[: limit - len(TRUNCATED_NOTE)] + TRUNCATED_NOTE


def check_op_id(op_id: str) -> str:
    if not isinstance(op_id, str) or not _OP_ID.match(op_id):
        raise ValueError(f"invalid operation id {op_id!r}")
    return op_id


def claim_marker(holder: str, op_id: str) -> str:
    return f"<!-- af-engine:claim holder={holder} op={check_op_id(op_id)} -->"


def release_marker(holder: str, op_id: str) -> str:
    return f"<!-- af-engine:release holder={holder} op={check_op_id(op_id)} -->"


def op_marker(op_id: str) -> str:
    """Hidden tag the engine appends to a comment so recovery can find it after a crash."""
    return f"<!-- af-engine:op id={check_op_id(op_id)} -->"


def same_login(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and a.casefold() == b.casefold()


@dataclass(frozen=True)
class ClaimMark:
    holder: str
    op: str
    comment: int


def live_claims(comments: list[Comment]) -> list[ClaimMark]:
    """Unreleased claim markers, oldest first.

    A marker counts only when the comment's author is the holder it names, so
    nobody can claim or release on another's behalf. A release cancels every
    earlier claim by the same holder.
    """
    live: list[ClaimMark] = []
    for c in sorted(comments, key=lambda c: c.id):
        for m in MARKER.finditer(c.body):
            if not same_login(c.author, m["holder"]):
                continue
            if m["kind"] == "claim":
                live.append(ClaimMark(c.author, m["op"], c.id))
            else:
                live = [x for x in live if not same_login(x.holder, c.author)]
    return live


def owner_from(comments: list[Comment]) -> str | None:
    live = live_claims(comments)
    return live[0].holder if live else None


# Fake forge ---------------------------------------------------------------

RAISE = "raise"
APPLY_AMBIGUOUS = "apply-ambiguous"
EPOCH = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)


@dataclass
class _Item:
    ref: str
    title: str
    body: str
    labels: set[str]
    state: str
    author: str
    created: dt.datetime
    assignees: list[str] = field(default_factory=list)
    reason: str | None = None


@dataclass
class FakeForge:
    """In-memory forge with atomic claims and fault injection.

    `inject(op, fault, times=1)` makes the next `times` calls of `op` (or every
    call when `times` is None) raise `ForgeError` (`RAISE`), return an
    `Outcome` without changing anything, or apply the write and then report
    AMBIGUOUS (`APPLY_AMBIGUOUS`). `calls` records every call.
    """

    login: str = "af-bot"
    caps: frozenset[str] = frozenset({"work.claim_atomic", "merge.exact_head"})
    calls: list[tuple] = field(default_factory=list)
    bodies: dict[str, str] = field(default_factory=dict)
    _items: dict[str, _Item] = field(default_factory=dict)
    _changes: dict[str, Change] = field(default_factory=dict)
    _comments: dict[str, list[Comment]] = field(default_factory=dict)
    _claims: dict[str, tuple[str, str]] = field(default_factory=dict)
    _branches: dict[str, str] = field(default_factory=dict)
    _files: dict[tuple[str, str], list[tuple[str, int, int]]] = field(default_factory=dict)
    _checks: dict[str, list[Check]] = field(default_factory=dict)
    _protected: set[str] = field(default_factory=set)
    _faults: dict[str, list[Any]] = field(default_factory=dict)
    _next: int = 1
    _clock: int = 0

    # Test helpers

    def inject(self, op: str, fault: Any, times: int | None = 1) -> None:
        self._faults.setdefault(op, []).append([fault, times])

    def add_item(self, title: str = "item", labels: tuple[str, ...] = (), body: str = "", author: str = "someone",
                 created: dt.datetime | None = None, state: str = "open") -> str:
        ref = self._ref()
        self._items[ref] = _Item(ref, title, body, set(labels), state, author, created or self._tick())
        return ref

    def push(self, branch: str, head: str) -> None:
        """Simulate a push: the branch now points at `head`, and any open change on it follows."""
        self._branches[branch] = head
        for ref, ch in self._changes.items():
            if ch.branch == branch and ch.state == "open":
                self._changes[ref] = replace(ch, head=head)

    def move_head(self, ref: str, head: str) -> None:
        self.push(self._changes[ref].branch, head)

    def seize(self, ref: str, other: str) -> None:
        """Another claimant takes the item."""
        self._claims[ref] = (other, "external")
        self._items[ref].assignees = [other]

    def drop_claim(self, ref: str) -> None:
        self._claims.pop(ref, None)

    def merge_externally(self, ref: str, head: str | None = None) -> None:
        ch = self._changes[ref]
        h = head or ch.head
        self._changes[ref] = replace(ch, state="merged", head=h, merged_head=h, merge_commit=f"m{h}")

    def close_change(self, ref: str) -> None:
        self._changes[ref] = replace(self._changes[ref], state="closed")

    def set_files(self, ref: str, files: list[tuple[str, int, int]], head: str | None = None) -> None:
        self._files[(ref, head or self._changes[ref].head)] = list(files)

    def set_checks(self, head: str, checks: list[Check]) -> None:
        self._checks[head] = list(checks)

    def set_mergeable(self, ref: str, mergeable: bool | None) -> None:
        self._changes[ref] = replace(self._changes[ref], mergeable=mergeable)

    def protect(self, ref: str) -> None:
        """Branch protection blocks merging this change."""
        self._protected.add(ref)

    def post_as(self, ref: str, author: str, body: str) -> None:
        self._add_comment(ref, author, body)

    def ops(self) -> list[str]:
        return [c[0] for c in self.calls]

    # Plumbing

    def _ref(self) -> str:
        ref = str(self._next)
        self._next += 1
        return ref

    def _tick(self) -> dt.datetime:
        self._clock += 1
        return EPOCH + dt.timedelta(minutes=self._clock)

    def _fault(self, op: str) -> Any:
        queue = self._faults.get(op) or []
        if not queue:
            return None
        entry = queue[0]
        if entry[1] is not None:
            entry[1] -= 1
            if entry[1] <= 0:
                queue.pop(0)
        return entry[0]

    def _read(self, op: str, *args: Any) -> None:
        self.calls.append((op, *args))
        if self._fault(op) is not None:
            raise ForgeError(f"{op}: injected failure")

    def _write(self, op: str, args: tuple, apply: Callable[[], Any], pair: bool = False) -> Any:
        self.calls.append((op, *args))
        fault = self._fault(op)
        if fault == RAISE:
            raise ForgeError(f"{op}: injected failure")
        if isinstance(fault, Outcome):
            return (fault, None) if pair else fault
        result = apply()
        if fault == APPLY_AMBIGUOUS:
            return (Outcome.AMBIGUOUS, None) if pair else Outcome.AMBIGUOUS
        return result

    def _item(self, ref: str) -> _Item:
        if ref not in self._items:
            raise ForgeError(f"no work item {ref}")
        return self._items[ref]

    def _change(self, ref: str) -> Change:
        if ref not in self._changes:
            raise ForgeError(f"no change {ref}")
        return self._changes[ref]

    def _add_comment(self, ref: str, author: str, body: str) -> None:
        cid = sum(len(v) for v in self._comments.values()) + 1
        self._comments.setdefault(ref, []).append(Comment(cid, author, self._tick(), body))

    # EngineForge

    def identity(self) -> str:
        self._read("identity")
        return self.login

    def capabilities(self) -> frozenset[str]:
        return self.caps

    def items(self, label: str, state: str = "open") -> list[WorkItem]:
        self._read("items", label, state)
        found = [i for i in self._items.values() if label in i.labels and (state == "all" or i.state == state)]
        return [self._snapshot(i) for i in sorted(found, key=lambda i: (i.created, int(i.ref)))]

    def item(self, ref: str) -> WorkItem:
        self._read("item", ref)
        return self._snapshot(self._item(ref))

    def _snapshot(self, i: _Item) -> WorkItem:
        return WorkItem(i.ref, i.title, i.body, frozenset(i.labels), i.state, tuple(i.assignees), i.author, i.created)

    def comments(self, ref: str) -> list[Comment]:
        self._read("comments", ref)
        if ref not in self._items and ref not in self._changes:
            raise ForgeError(f"no work item or change {ref}")
        return list(self._comments.get(ref, ()))

    def owner(self, ref: str) -> str | None:
        self._read("owner", ref)
        self._item(ref)
        held = self._claims.get(ref)
        return held[0] if held else None

    def claim(self, ref: str, claimant: str, op_id: str) -> Outcome:
        check_op_id(op_id)

        def apply() -> Outcome:
            if ref not in self._items:
                return Outcome.REFUSED
            held = self._claims.get(ref)
            if held and not same_login(held[0], claimant):
                return Outcome.CONFLICT
            if not held:
                self._claims[ref] = (claimant, op_id)
                self._items[ref].assignees = [claimant]
            return Outcome.OK

        return self._write("claim", (ref, claimant, op_id), apply)

    def release(self, ref: str, claimant: str, op_id: str) -> Outcome:
        check_op_id(op_id)

        def apply() -> Outcome:
            if ref not in self._items:
                return Outcome.REFUSED
            held = self._claims.get(ref)
            if held and same_login(held[0], claimant):
                del self._claims[ref]
                self._items[ref].assignees = [a for a in self._items[ref].assignees if not same_login(a, claimant)]
            return Outcome.OK  # not holding it (any more) is what release asks for

        return self._write("release", (ref, claimant, op_id), apply)

    def open_change(self, branch: str, base: str, title: str, body: str, draft: bool = True,
                    item: str | None = None) -> tuple[Outcome, str | None]:
        def apply() -> tuple[Outcome, str | None]:
            for ref, ch in self._changes.items():
                if ch.branch == branch and ch.state == "open":
                    return Outcome.OK, ref
            if branch not in self._branches or not title.strip():
                return Outcome.REFUSED, None
            ref = self._ref()
            self._changes[ref] = Change(ref=ref, head=self._branches[branch], base=base, branch=branch, draft=draft,
                                        state="open", author=self.login, title=title, mergeable=True)
            self._comments.setdefault(ref, [])
            self.bodies[ref] = cap_body(body)
            return Outcome.OK, ref

        return self._write("open_change", (branch, base, title, draft, item), apply, pair=True)

    def change(self, ref: str) -> Change:
        self._read("change", ref)
        return self._change(ref)

    def find_change(self, branch: str) -> Change | None:
        self._read("find_change", branch)
        found = [c for c in self._changes.values() if c.branch == branch]
        opened = [c for c in found if c.state == "open"]
        if len(opened) > 1:
            raise ForgeError(f"more than one open change for {branch}")
        if opened:
            return opened[0]
        return max(found, key=lambda c: int(c.ref)) if found else None

    def changed_files(self, ref: str, head: str) -> list[tuple[str, int, int]]:
        self._read("changed_files", ref, head)
        ch = self._change(ref)
        if ch.head != head:
            raise ForgeError(f"change {ref} is at {ch.head}, not {head}")
        if (ref, head) not in self._files:
            raise ForgeError(f"files of change {ref} at {head} unknown")
        return list(self._files[(ref, head)])

    def checks(self, head: str) -> list[Check]:
        self._read("checks", head)
        return list(self._checks.get(head, ()))

    def comment(self, ref: str, body: str) -> Outcome:
        def apply() -> Outcome:
            if ref not in self._items and ref not in self._changes:
                return Outcome.REFUSED
            self._add_comment(ref, self.login, cap_body(body))
            return Outcome.OK

        return self._write("comment", (ref, body), apply)

    def mark_ready(self, ref: str, head: str) -> Outcome:
        def apply() -> Outcome:
            ch = self._changes.get(ref)
            if ch is None or ch.state != "open":
                return Outcome.REFUSED
            if ch.head != head:
                return Outcome.CONFLICT
            if ch.draft:
                self._changes[ref] = replace(ch, draft=False)
            return Outcome.OK

        return self._write("mark_ready", (ref, head), apply)

    def merge(self, ref: str, head: str, method: str = "squash") -> Outcome:
        def apply() -> Outcome:
            ch = self._changes.get(ref)
            if ch is None or method not in MERGE_METHODS:
                return Outcome.REFUSED
            if ch.state == "merged":
                return Outcome.OK if ch.merged_head == head else Outcome.CONFLICT
            if ch.state != "open":
                return Outcome.REFUSED
            if ch.head != head:
                return Outcome.CONFLICT
            if ch.draft or ch.mergeable is False or ref in self._protected:
                return Outcome.REFUSED
            self.merge_externally(ref, head)
            return Outcome.OK

        return self._write("merge", (ref, head, method), apply)

    def close(self, ref: str, reason: str = "completed") -> Outcome:
        def apply() -> Outcome:
            it = self._items.get(ref)
            if it is None or reason not in CLOSE_REASONS:
                return Outcome.REFUSED
            if it.state != "closed":
                it.state, it.reason = "closed", reason
            return Outcome.OK

        return self._write("close", (ref, reason), apply)
