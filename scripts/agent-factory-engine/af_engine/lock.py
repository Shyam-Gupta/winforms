"""Compute and verify `.agent-factory/harness.lock`.

The lock's `sha256` is the SHA-256 over, for each file in `files` order,
`"<file>\\n<sha256 hex of the file's bytes on disk>\\n"`, with paths relative to
`vendored`.
"""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

LOCK_PATH = Path(".agent-factory") / "harness.lock"
_KEYS = {"source", "commit", "vendored", "files", "sha256"}


class LockError(Exception):
    """The lock is missing, malformed or names a file that cannot be read."""


@dataclass(frozen=True)
class LockCheck:
    expected: str
    actual: str

    @property
    def ok(self) -> bool:
        return self.expected == self.actual


def _safe_relative(value: object, what: str) -> PurePosixPath:
    if not isinstance(value, str) or not value:
        raise LockError(f"{what} must be a non-empty string")
    p = PurePosixPath(value)
    if p.is_absolute() or ".." in p.parts or "\\" in value or ":" in value:
        raise LockError(f"{what} must be a relative path inside the repository: {value!r}")
    return p


def compute_hash(base: Path, files: list[str]) -> str:
    h = hashlib.sha256()
    for f in files:
        try:
            data = (base / f).read_bytes()
        except OSError as e:
            raise LockError(f"cannot read locked file {f}: {e}") from None
        h.update(f"{f}\n{hashlib.sha256(data).hexdigest()}\n".encode("utf-8"))
    return h.hexdigest()


def check(root: Path) -> LockCheck:
    path = Path(root) / LOCK_PATH
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise LockError(f"{path}: not found") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise LockError(f"{path}: unreadable: {e}") from None
    unknown = set(data) - _KEYS
    missing = _KEYS - set(data)
    if unknown or missing:
        raise LockError(f"{path}: unknown keys {sorted(unknown)}, missing keys {sorted(missing)}")
    vendored = _safe_relative(data["vendored"], "vendored")
    files = data["files"]
    if not isinstance(files, list) or not files:
        raise LockError(f"{path}: files must be a non-empty list")
    for f in files:
        _safe_relative(f, "files entry")
    expected = data["sha256"]
    if not isinstance(expected, str) or len(expected) != 64:
        raise LockError(f"{path}: sha256 must be a 64-character hex string")
    return LockCheck(expected=expected.lower(), actual=compute_hash(Path(root) / vendored, files))
