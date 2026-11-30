"""The gate: one explainable decision for a change at its current head (E5).

`decide(facts)` is a pure function: the same facts always give the same
decision, and acting on it is someone else's job. Missing information never
helps, human-review paths (F4) are held at every level, the policy must come
from the base branch (F3), and a reviewer's needs-human is final.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from .config import BUILTIN_HUMAN_REVIEW_PATHS, LEVELS, MERGE_STRATEGIES
from .forge import Change, Check

WAIT, REPAIR, REVIEW, HOLD, REFUSE, READY, MERGE = (
    "wait", "repair", "review", "hold-human", "refuse", "ready", "merge")
ACTIONS = (WAIT, REPAIR, REVIEW, HOLD, REFUSE, READY, MERGE)
VERDICTS = ("approve", "request-changes", "needs-human")


@dataclass(frozen=True)
class ReviewFacts:
    verdict: str
    head: str
    author_model: str | None
    reviewer_model: str | None


@dataclass(frozen=True)
class UsageFacts:
    credits: float | None
    within_cap: bool
    readable: bool


@dataclass(frozen=True)
class Facts:
    level: str
    merge_strategy: str
    change: Change | None  # None: unreadable
    head: str | None  # the head the engine published and gathered facts for
    files: list[tuple[str, int, int]] | None
    local_checks: list[tuple[str, bool, str]] | None  # (name, ok, head); None: not run or unreadable
    forge_checks: list[Check] | None
    review: ReviewFacts | None
    usage: UsageFacts | None
    repair_round: int
    repair_limit: int
    human_review_paths: tuple[str, ...] = BUILTIN_HUMAN_REVIEW_PATHS
    low_risk_max_files: int = 5
    low_risk_max_lines: int = 200
    policy_source: str = "base"


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    details: dict[str, Any] = field(default_factory=dict)
    dry_run: bool = False


@lru_cache(maxsize=256)
def _glob(pattern: str) -> re.Pattern[str]:
    """`**/` is zero or more directories, `**` anything, `*` and `?` stay within one segment.

    A pattern is anchored at the repository root; matching ignores case so a
    differently cased path is still held.
    """
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out), re.IGNORECASE | re.DOTALL)


def normalize_path(path: str) -> str:
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def matches(path: str, pattern: str) -> bool:
    return _glob(normalize_path(pattern)).fullmatch(normalize_path(path)) is not None


def human_paths_touched(files: list[tuple[str, int, int]], patterns: tuple[str, ...]) -> list[str]:
    return sorted({f[0] for f in files if any(matches(f[0], p) for p in patterns)})


def decide(facts: Facts) -> Decision:
    d = _decide(facts)
    if facts.level == "observe":
        return Decision(d.action, d.reason, d.details, dry_run=True)
    return d


def _repair_or_hold(f: Facts, reason: str, details: dict[str, Any]) -> Decision:
    details = {**details, "repair_round": f.repair_round, "repair_limit": f.repair_limit}
    if f.repair_round < f.repair_limit:
        return Decision(REPAIR, reason, details)
    return Decision(HOLD, f"{reason}; repair limit {f.repair_limit} reached", details)


def _decide(f: Facts) -> Decision:
    if f.policy_source != "base":
        return Decision(REFUSE, f"gate policy must come from the base branch, not {f.policy_source!r} (F3)")
    if f.level not in LEVELS or f.merge_strategy not in MERGE_STRATEGIES:
        return Decision(REFUSE, f"unknown autonomy {f.level!r} / merge strategy {f.merge_strategy!r}")
    # Needs-human is final, whichever head it was given for.
    if f.review is not None and f.review.verdict == "needs-human":
        return Decision(HOLD, "reviewer asked for a person (final)", {"review_head": f.review.head})
    if f.review is not None and f.review.verdict not in VERDICTS:
        return Decision(REFUSE, f"unrecognized review verdict {f.review.verdict!r}")
    if f.change is None:
        return Decision(REFUSE, "change could not be read")
    ch = f.change
    if ch.state != "open":
        return Decision(REFUSE, f"change {ch.ref} is {ch.state}, not open")
    if not f.head:
        return Decision(REFUSE, "the engine does not know which head it published")
    if ch.head != f.head:
        return Decision(HOLD, f"change head {ch.head} is not the published head {f.head}; someone else pushed",
                        {"head": ch.head, "expected": f.head})
    head = ch.head
    if f.usage is None or not f.usage.readable:
        return Decision(HOLD, "session usage could not be read (F7)")
    if not f.usage.within_cap:
        return Decision(HOLD, "session usage is over its cap (F7)", {"credits": f.usage.credits})
    if f.files is None:
        return Decision(REFUSE, "changed files could not be read")
    touched = human_paths_touched(f.files, f.human_review_paths)
    if touched:
        return Decision(HOLD, "change touches paths that always need a person (F4)", {"paths": touched})
    if f.review is not None:
        a, r = f.review.author_model, f.review.reviewer_model
        if not a or not r:
            return Decision(HOLD, "author or reviewer model unknown; independence cannot be shown (F2)")
        if a.casefold() == r.casefold():
            return Decision(HOLD, f"author and reviewer used the same model {a!r} (F2)")

    if f.local_checks is None:
        return Decision(WAIT, "local checks have not reported")
    if not f.local_checks:
        return Decision(REFUSE, "no local checks are defined; nothing shows the change works")
    current = [c for c in f.local_checks if c[2] == head]
    if len(current) != len(f.local_checks):
        return Decision(WAIT, "local checks are not all for the current head",
                        {"stale": sorted(c[0] for c in f.local_checks if c[2] != head)})
    if f.forge_checks is None:
        return Decision(WAIT, "forge checks could not be read yet")
    forge_now = [c for c in f.forge_checks if c.head == head]
    failed = sorted([c[0] for c in current if not c[1]] + [c.name for c in forge_now if c.failed])
    if failed:
        return _repair_or_hold(f, "checks failed", {"failed": failed})
    pending = sorted(c.name for c in forge_now if not c.passed)
    if pending:
        return Decision(WAIT, "forge checks are pending", {"pending": pending})

    if f.review is None or f.review.head != head:
        return Decision(REVIEW, "no review of the current head",
                        {"review_head": f.review.head if f.review else None})
    if f.review.verdict == "request-changes":
        return _repair_or_hold(f, "reviewer requested changes", {})
    if ch.mergeable is False:
        return _repair_or_hold(f, "change does not merge cleanly with its base", {})

    lines = sum(a + d for _, a, d in f.files)
    size = {"files": len(f.files), "lines": lines}
    if f.merge_strategy != "direct" or f.level in ("observe", "propose"):
        return Decision(READY, f"gate passed; autonomy {f.level}/{f.merge_strategy} leaves merging to a person", size)
    if ch.mergeable is None:
        return Decision(READY, "gate passed, but the forge has not said the change merges cleanly", size)
    if f.level == "merge-low-risk" and (len(f.files) > f.low_risk_max_files or lines > f.low_risk_max_lines):
        return Decision(READY, "gate passed, but the change is too large for merge-low-risk",
                        {**size, "max_files": f.low_risk_max_files, "max_lines": f.low_risk_max_lines})
    return Decision(MERGE, f"gate passed at {head}; autonomy {f.level} allows merging", {**size, "head": head})
