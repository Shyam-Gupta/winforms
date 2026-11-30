"""Job state store and intent journal under `<root>/.factory/` (F10, F12).

One versioned JSON record per job, written atomically (temp file, fsync,
`os.replace`). Each job has at most one pending intent, persisted before the
forge write it describes. An unreadable record is reported, never skipped, and
blocks new work. The JSONL event log is for people; decisions never read it.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

STATE_DIR = ".factory"
VERSION = 1
PARK_KINDS = ("auto", "human")
# Job stages, in loop order (see loop.py). `done` and `released` are terminal.
STAGES = (
    "claim", "fix", "publish", "test", "gate", "review", "repair", "propose", "ready", "waiting",
    "merge", "close", "release", "done", "released",
)
TERMINAL = ("done", "released")
_JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_FIELDS = {
    "version", "id", "item", "stage", "branch", "head", "change", "parked",
    "attempts", "repair_round", "intent", "created", "updated",
}


class StateError(Exception):
    """A state operation could not be performed safely."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Intent:
    id: str
    op: str
    args: dict[str, Any]
    created: str


@dataclass
class Parked:
    reason: str
    kind: str
    since: str
    retry_at: str | None = None


@dataclass
class Job:
    id: str
    item: str
    stage: str
    created: str
    updated: str
    branch: str | None = None
    head: str | None = None
    change: int | None = None
    parked: Parked | None = None
    attempts: int = 0
    repair_round: int = 0
    intent: Intent | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_record(self) -> dict[str, Any]:
        rec = {k: v for k, v in asdict(self).items() if k != "extra"}
        return {"version": VERSION, **rec, **self.extra}


@dataclass(frozen=True)
class Unreadable:
    """A job record that exists but cannot be trusted. It blocks new work."""

    id: str
    path: str
    error: str


def _check(cond: bool, what: str) -> None:
    if not cond:
        raise ValueError(what)


def _opt(value: Any, typ: type | tuple[type, ...]) -> bool:
    return value is None or (isinstance(value, typ) and not isinstance(value, bool))


def job_from_record(rec: Any) -> Job:
    _check(isinstance(rec, dict), "record is not an object")
    _check(rec.get("version") == VERSION, f"unsupported version {rec.get('version')!r}")
    for key in ("id", "item", "stage", "created", "updated"):
        _check(isinstance(rec.get(key), str) and rec[key] != "", f"{key} must be a non-empty string")
    for key in ("branch", "head"):
        _check(_opt(rec.get(key), str), f"{key} must be a string or null")
    _check(_opt(rec.get("change"), int), "change must be an integer or null")
    for key in ("attempts", "repair_round"):
        v = rec.get(key, 0)
        _check(isinstance(v, int) and not isinstance(v, bool) and v >= 0, f"{key} must be a non-negative integer")

    parked = None
    if rec.get("parked") is not None:
        p = rec["parked"]
        _check(isinstance(p, dict) and set(p) <= {"reason", "kind", "since", "retry_at"}, "parked is malformed")
        _check(isinstance(p.get("reason"), str) and p.get("kind") in PARK_KINDS, "parked needs reason and kind")
        _check(isinstance(p.get("since"), str) and _opt(p.get("retry_at"), str), "parked times are malformed")
        parked = Parked(p["reason"], p["kind"], p["since"], p.get("retry_at"))

    intent = None
    if rec.get("intent") is not None:
        i = rec["intent"]
        _check(isinstance(i, dict) and set(i) == {"id", "op", "args", "created"}, "intent is malformed")
        _check(all(isinstance(i[k], str) and i[k] for k in ("id", "op", "created")), "intent fields are malformed")
        _check(isinstance(i["args"], dict), "intent args must be an object")
        intent = Intent(i["id"], i["op"], i["args"], i["created"])

    return Job(
        id=rec["id"],
        item=rec["item"],
        stage=rec["stage"],
        created=rec["created"],
        updated=rec["updated"],
        branch=rec.get("branch"),
        head=rec.get("head"),
        change=rec.get("change"),
        parked=parked,
        attempts=rec.get("attempts", 0),
        repair_round=rec.get("repair_round", 0),
        intent=intent,
        extra={k: v for k, v in rec.items() if k not in _FIELDS},
    )


def _fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return  # Directories cannot be opened for fsync on Windows; NTFS journals the rename.
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                # Windows refuses the rename while a reader has the target open; retry briefly.
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)


class StateStore:
    def __init__(self, root: Path, clock: Callable[[], datetime] = utc_now) -> None:
        self.dir = Path(root) / STATE_DIR
        self.jobs_dir = self.dir / "jobs"
        self.log_path = self.dir / "log.jsonl"
        self.clock = clock

    def now(self) -> str:
        return iso(self.clock())

    def ensure(self) -> None:
        self.jobs_dir.mkdir(parents=True, exist_ok=True)

    def path(self, job_id: str) -> Path:
        if not _JOB_ID.match(job_id):
            raise StateError(f"invalid job id {job_id!r}")
        return self.jobs_dir / f"{job_id}.json"

    # Reading

    def load(self, job_id: str) -> Job:
        path = self.path(job_id)
        try:
            job = job_from_record(json.loads(path.read_bytes().decode("utf-8")))
        except FileNotFoundError:
            raise StateError(f"job {job_id} not found") from None
        except (OSError, UnicodeDecodeError, ValueError) as e:
            raise StateError(f"job {job_id} is unreadable: {e}") from None
        if job.id != job_id:
            raise StateError(f"job {job_id} is unreadable: record id is {job.id!r}")
        return job

    def load_all(self) -> list[Job | Unreadable]:
        if not self.jobs_dir.exists():
            return []
        out: list[Job | Unreadable] = []
        for path in sorted(self.jobs_dir.iterdir()):
            if path.name.startswith("."):
                continue  # leftover temp file from an interrupted write; the old record still stands
            if path.suffix != ".json" or not path.is_file():
                out.append(Unreadable(path.name, str(path), "unexpected entry in jobs directory"))
                continue
            try:
                out.append(self.load(path.stem))
            except StateError as e:
                out.append(Unreadable(path.stem, str(path), str(e)))
        return out

    def blocks_new_work(self) -> bool:
        """True when any record is unreadable: its work item is unknown, so nothing new may start."""
        return any(isinstance(j, Unreadable) for j in self.load_all())

    # Writing

    def save(self, job: Job) -> Job:
        job.updated = self.now()
        data = json.dumps(job.to_record(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        self.ensure()
        atomic_write(self.path(job.id), data.encode("utf-8"))
        return job

    def create(self, job_id: str, item: str, stage: str = "claim") -> Job:
        path = self.path(job_id)
        if path.exists():
            raise StateError(f"job {job_id} already exists")
        now = self.now()
        job = self.save(Job(id=job_id, item=item, stage=stage, created=now, updated=now))
        self.log("job.created", job=job_id, item=item, stage=stage)
        return job

    def set_stage(self, job: Job, stage: str) -> Job:
        before = job.stage
        job.stage = stage
        self.save(job)
        self.log("job.stage", job=job.id, before=before, after=stage)
        return job

    def begin_intent(self, job: Job, op: str, args: dict[str, Any] | None = None) -> Intent:
        """Persist an intent before the forge write it describes (F10)."""
        if job.intent is not None:
            raise StateError(f"job {job.id} already has pending intent {job.intent.op} ({job.intent.id})")
        intent = Intent(id=uuid.uuid4().hex, op=op, args=dict(args or {}), created=self.now())
        job.intent = intent
        try:
            self.save(job)
        except BaseException:
            job.intent = None
            raise
        self.log("intent.begin", job=job.id, intent=intent.id, op=op, args=intent.args)
        return intent

    def finish_intent(self, job: Job, result: str, stage: str | None = None) -> Job:
        """Clear the pending intent; with `stage`, advance in the same atomic write so a crash cannot split them."""
        if job.intent is None:
            raise StateError(f"job {job.id} has no pending intent")
        intent = job.intent
        before = job.stage
        job.intent = None
        if stage is not None:
            job.stage = stage
        self.save(job)
        self.log("intent.finish", job=job.id, intent=intent.id, op=intent.op, result=result)
        if stage is not None and stage != before:
            self.log("job.stage", job=job.id, before=before, after=stage)
        return job

    def park(self, job: Job, reason: str, kind: str, retry_at: str | None = None) -> Job:
        if kind not in PARK_KINDS:
            raise StateError(f"park kind must be one of {PARK_KINDS}, got {kind!r}")
        job.parked = Parked(reason=reason, kind=kind, since=self.now(), retry_at=retry_at)
        self.save(job)
        self.log("job.parked", job=job.id, reason=reason, kind=kind, retry_at=retry_at)
        return job

    def unpark(self, job: Job, why: str) -> Job:
        job.parked = None
        self.save(job)
        self.log("job.resumed", job=job.id, why=why)
        return job

    def log(self, event: str, **fields: Any) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"ts": self.now(), "event": event, **fields}, ensure_ascii=False, sort_keys=False)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
