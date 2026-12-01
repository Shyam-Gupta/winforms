"""Strict loader for `.agent-factory/engine.toml`.

Unknown keys and sections are errors, types are checked, and the built-in safety
lists (human-review paths, denied tools) can only be extended, never shortened.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONFIG_PATH = Path(".agent-factory") / "engine.toml"
SCHEMA = 1

UPSTREAM_URL = "https://github.com/dotnet/winforms"
DEFAULT_ALLOW = ("https://github.com/Shyam-Gupta/winforms",)

LEVELS = ("observe", "propose", "merge-low-risk", "merge-within-policy")
MERGE_STRATEGIES = ("direct", "propose-only")
ROLES = ("author", "reviewer")
CHECK_KEYS = ("id", "run", "timeout")
CHECK_DEFAULT_TIMEOUT = 3600
_CHECK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TESTS_CHECK_ID = "tests"  # the targeted-tests check's id in results; no [[checks]] entry may use it
TESTS_KEYS = ("require_for", "exempt", "retry_failures", "baseline", "max_retry")
TESTS_DEFAULT_MAX_RETRY = 50
TEST_TARGET_KEYS = ("id", "paths", "project", "timeout")
TEST_PROJECT_SUFFIXES = (".csproj", ".vbproj")
_PROJECT_SEGMENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9 ._+()-]*$")

# F4: always held for a person at every autonomy level. Config may add, never remove.
BUILTIN_HUMAN_REVIEW_PATHS: tuple[str, ...] = (
    ".agent-factory/**",
    ".github/**",
    "eng/**",
    "azure-pipelines*.yml",
    "scripts/agent-factory/**",
    "scripts/agent-factory-engine/**",
    "docs/constitution.md",
    "docs/factory/**",
    "**/PublicAPI.*.txt",
    "**/*.props",
    "**/*.targets",
    "global.json",
    "NuGet.config",
    "**/*.csproj",
)

# Minimum Copilot CLI `--deny-tool` list for every session. Config may add, never remove.
BUILTIN_DENIED_TOOLS: tuple[str, ...] = (
    "shell(git push)",
    "shell(git merge)",
    "shell(git remote)",
    "shell(gh)",
    "shell(az)",
    "shell(curl)",
    "shell(wget)",
    "shell(Invoke-WebRequest)",
    "shell(Invoke-RestMethod)",
)


class ConfigError(Exception):
    """The engine config is missing, unreadable or invalid."""


def normalize_url(url: str) -> str:
    """Canonical form used for allowlist comparison."""
    u = url.strip().rstrip("/")
    if u.lower().endswith(".git"):
        u = u[:-4]
    return u.lower()


def write_refusal(url: str, allow: tuple[str, ...]) -> str | None:
    """Return why writes to `url` are refused, or None when allowed."""
    norm = normalize_url(url)
    if norm == normalize_url(UPSTREAM_URL):
        return f"{url} is the upstream repository; the engine never writes to it"
    if norm not in {normalize_url(a) for a in allow}:
        return f"{url} is not in [forge] allow ({', '.join(allow) or 'empty'})"
    return None


@dataclass(frozen=True)
class ForgeConfig:
    url: str
    allow: tuple[str, ...] = DEFAULT_ALLOW
    base: str = "main"
    identity: str | None = None  # expected forge login; the engine refuses to act as anyone else
    remote: str = "fork"  # local git remote the engine pushes job branches to; its URL must be `url`

    def write_refusal(self) -> str | None:
        return write_refusal(self.url, self.allow)

    def assert_write_allowed(self) -> None:
        reason = self.write_refusal()
        if reason:
            raise ConfigError(f"forge writes refused: {reason}")


@dataclass(frozen=True)
class AutonomyConfig:
    level: str = "observe"
    merge_strategy: str = "propose-only"
    ready_label: str = "factory-ready"
    hold_label: str = "factory-hold"  # intake skips items with this label

    @property
    def may_merge(self) -> bool:
        return self.level in ("merge-low-risk", "merge-within-policy") and self.merge_strategy == "direct"


@dataclass(frozen=True)
class LimitsConfig:
    max_jobs: int = 1
    repair_rounds: int = 2
    step_minutes: int = 120  # upper bound on any one session or check
    retry_minutes: int = 10  # first backoff after a retryable failure; doubles per attempt
    max_attempts: int = 5  # retryable failures in a row before a job is parked for a person


@dataclass(frozen=True)
class RoleConfig:
    model: str | None = None
    credits: int = 20000
    continues: int = 20
    minutes: int = 60
    denied_tools: tuple[str, ...] = BUILTIN_DENIED_TOOLS


@dataclass(frozen=True)
class GuardrailsConfig:
    human_review_paths: tuple[str, ...] = BUILTIN_HUMAN_REVIEW_PATHS
    low_risk_max_files: int = 5
    low_risk_max_lines: int = 200


@dataclass(frozen=True)
class CheckDef:
    """One `[[checks]]` entry: an argv run in the job worktree at the exact head."""

    id: str
    run: tuple[str, ...]
    timeout: int = CHECK_DEFAULT_TIMEOUT


@dataclass(frozen=True)
class TestTargetDef:
    """One `[[test_targets]]` entry: a test project to run when a changed file matches one of `paths`."""

    id: str
    paths: tuple[str, ...]
    project: str  # repository-relative, forward slashes, ends in .csproj or .vbproj
    timeout: int = CHECK_DEFAULT_TIMEOUT


@dataclass(frozen=True)
class TestsDef:
    """`[tests]` plus `[[test_targets]]`: which test projects the targeted-tests check runs for a change."""

    targets: tuple[TestTargetDef, ...] = ()
    require_for: tuple[str, ...] = ()  # a changed file matching these (and not `exempt`) must map to a target
    exempt: tuple[str, ...] = ()
    retry_failures: bool = True  # re-run failed tests once at the head; those that then pass are flaky
    baseline: bool = True  # tests still failing that also fail at the base commit are pre-existing
    max_retry: int = TESTS_DEFAULT_MAX_RETRY  # more failed tests than this: no retry or baseline, the check fails


@dataclass(frozen=True)
class EngineConfig:
    forge: ForgeConfig
    autonomy: AutonomyConfig
    limits: LimitsConfig
    roles: dict[str, RoleConfig]
    guardrails: GuardrailsConfig
    checks: tuple[CheckDef, ...] = ()  # empty: the default build check
    tests: TestsDef | None = None  # None: no targeted-tests check
    paused: bool = False
    halt: bool = False
    source: str = ""


def load(root: Path) -> EngineConfig:
    path = Path(root) / CONFIG_PATH
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise ConfigError(f"{path}: not found") from None
    except OSError as e:
        raise ConfigError(f"{path}: unreadable: {e}") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ConfigError(f"{path}: invalid TOML: {e}") from None
    return loads(text, str(path))


def loads(text: str, source: str = "engine.toml") -> EngineConfig:
    """Parse engine.toml text, e.g. the base commit's copy read with `git show` (F3)."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{source}: invalid TOML: {e}") from None
    return parse(data, source)


def parse(data: dict[str, Any], source: str = "engine.toml") -> EngineConfig:
    t = _Table(data, source)
    t.allow_keys("schema", "paused", "halt", "forge", "autonomy", "limits", "roles", "guardrails", "checks", "tests",
                 "test_targets")
    schema = t.int("schema", None)
    if schema != SCHEMA:
        raise ConfigError(f"{source}: schema must be {SCHEMA}, got {schema!r}")

    f = t.table("forge", required=True)
    f.allow_keys("url", "allow", "base", "identity", "remote")
    forge = ForgeConfig(
        url=f.str("url", None),
        allow=f.str_list("allow", DEFAULT_ALLOW),
        base=f.str("base", "main"),
        identity=f.str("identity", None, required=False),
        remote=f.str("remote", "fork"),
    )
    if forge.remote.startswith("-") or not re.fullmatch(r"[A-Za-z0-9._-]+", forge.remote):
        raise ConfigError(f"{source}: forge.remote must be a plain git remote name, got {forge.remote!r}")

    a = t.table("autonomy")
    a.allow_keys("level", "merge_strategy", "ready_label", "hold_label")
    autonomy = AutonomyConfig(
        level=a.choice("level", LEVELS, "observe"),
        merge_strategy=a.choice("merge_strategy", MERGE_STRATEGIES, "propose-only"),
        ready_label=a.str("ready_label", "factory-ready"),
        hold_label=a.str("hold_label", "factory-hold"),
    )

    lim = t.table("limits")
    lim.allow_keys("max_jobs", "repair_rounds", "step_minutes", "retry_minutes", "max_attempts")
    limits = LimitsConfig(
        max_jobs=lim.int("max_jobs", 1, minimum=1),
        repair_rounds=lim.int("repair_rounds", 2, minimum=0),
        step_minutes=lim.int("step_minutes", 120, minimum=1),
        retry_minutes=lim.int("retry_minutes", 10, minimum=1),
        max_attempts=lim.int("max_attempts", 5, minimum=1),
    )

    r = t.table("roles")
    r.allow_keys(*ROLES)
    roles: dict[str, RoleConfig] = {}
    for name in ROLES:
        rt = r.table(name)
        rt.allow_keys("model", "credits", "continues", "minutes", "denied_tools")
        roles[name] = RoleConfig(
            model=rt.str("model", None, required=False),
            credits=rt.int("credits", 20000, minimum=1),
            continues=rt.int("continues", 20, minimum=0),
            minutes=rt.int("minutes", 60, minimum=1),
            denied_tools=_extend(BUILTIN_DENIED_TOOLS, rt.str_list("denied_tools", ())),
        )
    author, reviewer = roles["author"].model, roles["reviewer"].model
    if author and reviewer and author == reviewer:
        raise ConfigError(f"{source}: [roles] author and reviewer must use different models (F2), both are {author!r}")

    g = t.table("guardrails")
    g.allow_keys("human_review_paths", "low_risk_max_files", "low_risk_max_lines")
    guardrails = GuardrailsConfig(
        human_review_paths=_extend(BUILTIN_HUMAN_REVIEW_PATHS, g.str_list("human_review_paths", ())),
        low_risk_max_files=g.int("low_risk_max_files", 5, minimum=0),
        low_risk_max_lines=g.int("low_risk_max_lines", 200, minimum=0),
    )

    checks = parse_checks(data.get("checks", _MISSING), source)
    tests = parse_tests(data.get("tests", _MISSING), data.get("test_targets", _MISSING), source)
    check_tests_id(checks, tests, source)
    return EngineConfig(
        forge=forge,
        autonomy=autonomy,
        limits=limits,
        roles=roles,
        guardrails=guardrails,
        checks=checks,
        tests=tests,
        paused=t.bool("paused", False),
        halt=t.bool("halt", False),
        source=source,
    )


def parse_checks(raw: Any, source: str = "engine.toml") -> tuple[CheckDef, ...]:
    """Validate `[[checks]]`. Absent is `()` (the default build check); anything malformed is an error.

    `checks.trusted_specs` uses this same validator on the base commit's file (F3).
    """
    if raw is _MISSING or raw is None:
        return ()
    where = f"{source}: checks"
    if not isinstance(raw, list) or not raw:
        raise ConfigError(f"{where} must be a non-empty array of tables ([[checks]])")
    out: list[CheckDef] = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"{where}[{i}] must be a table")
        unknown = sorted(set(entry) - set(CHECK_KEYS))
        if unknown:
            raise ConfigError(f"{where}[{i}]: unknown key(s) {', '.join(unknown)} (allowed: {', '.join(CHECK_KEYS)})")
        cid, argv, timeout = entry.get("id"), entry.get("run"), entry.get("timeout", CHECK_DEFAULT_TIMEOUT)
        if not isinstance(cid, str) or not _CHECK_ID.match(cid):
            raise ConfigError(f"{where}[{i}].id must match {_CHECK_ID.pattern}")
        if cid in {c.id for c in out}:
            raise ConfigError(f"{where}: duplicate id {cid!r}")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
            raise ConfigError(f"{where}[{i}].run must be a non-empty list of non-empty strings")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
            raise ConfigError(f"{where}[{i}].timeout must be an integer >= 1")
        out.append(CheckDef(cid, tuple(argv), timeout))
    return tuple(out)


def project_path_error(project: Any) -> str | None:
    """Why `project` is not a safe repository-relative .csproj/.vbproj path, or None when it is.

    Forward slashes only, no drive, no leading slash, no `.`/`..` or empty segments, no segment that could be read
    as an option. Symlinks are checked against the worktree when the check runs.
    """
    if not isinstance(project, str) or not project:
        return "must be a non-empty string"
    if "\\" in project:
        return "must use forward slashes"
    if project.startswith("/") or re.match(r"^[A-Za-z]:", project):
        return "must be relative to the repository root"
    segments = project.split("/")
    for s in segments:
        if s in ("", ".", ".."):
            return "must not contain empty, '.' or '..' segments"
        if not _PROJECT_SEGMENT.match(s):
            return f"segment {s!r} has unsupported characters"
    if not project.lower().endswith(TEST_PROJECT_SUFFIXES):
        return f"must end in {' or '.join(TEST_PROJECT_SUFFIXES)}"
    return None


def _glob_error(pattern: str) -> str | None:
    p = pattern.replace("\\", "/")
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p):
        return "must be relative to the repository root"
    if ".." in p.split("/"):
        return "must not contain '..'"
    return None


def _globs(raw: Any, where: str, required: bool) -> tuple[str, ...]:
    if raw is _MISSING:
        if required:
            raise ConfigError(f"{where} is required")
        return ()
    if not isinstance(raw, list) or (required and not raw) or not all(isinstance(v, str) and v.strip() for v in raw):
        raise ConfigError(f"{where} must be a {'non-empty ' if required else ''}list of non-empty strings")
    for v in raw:
        err = _glob_error(v)
        if err:
            raise ConfigError(f"{where}: pattern {v!r} {err}")
    return tuple(raw)


def parse_tests(tests_raw: Any, targets_raw: Any, source: str = "engine.toml") -> TestsDef | None:
    """Validate `[tests]` and `[[test_targets]]`. Both absent is None (no targeted-tests check).

    `checks.trusted_tests` uses this same validator on the base commit's file (F3). None counts as absent.
    """
    tests_raw = _MISSING if tests_raw is None else tests_raw
    targets_raw = _MISSING if targets_raw is None else targets_raw
    if tests_raw is _MISSING and targets_raw is _MISSING:
        return None
    require_for: tuple[str, ...] = ()
    exempt: tuple[str, ...] = ()
    retry_failures, baseline, max_retry = True, True, TESTS_DEFAULT_MAX_RETRY
    if tests_raw is not _MISSING:
        if not isinstance(tests_raw, dict):
            raise ConfigError(f"{source}: tests must be a table")
        unknown = sorted(set(tests_raw) - set(TESTS_KEYS))
        if unknown:
            raise ConfigError(f"{source}: unknown key(s) in [tests]: {', '.join(unknown)} "
                              f"(allowed: {', '.join(TESTS_KEYS)})")
        require_for = _globs(tests_raw.get("require_for", _MISSING), f"{source}: tests.require_for", False)
        exempt = _globs(tests_raw.get("exempt", _MISSING), f"{source}: tests.exempt", False)
        t = _Table(tests_raw, source, "tests")
        retry_failures = t.bool("retry_failures", True)
        baseline = t.bool("baseline", True)
        max_retry = t.int("max_retry", TESTS_DEFAULT_MAX_RETRY, minimum=0)
    targets: list[TestTargetDef] = []
    if targets_raw is not _MISSING:
        where = f"{source}: test_targets"
        if not isinstance(targets_raw, list) or not targets_raw:
            raise ConfigError(f"{where} must be a non-empty array of tables ([[test_targets]])")
        for i, entry in enumerate(targets_raw):
            if not isinstance(entry, dict):
                raise ConfigError(f"{where}[{i}] must be a table")
            unknown = sorted(set(entry) - set(TEST_TARGET_KEYS))
            if unknown:
                raise ConfigError(f"{where}[{i}]: unknown key(s) {', '.join(unknown)} "
                                  f"(allowed: {', '.join(TEST_TARGET_KEYS)})")
            tid, project = entry.get("id"), entry.get("project")
            timeout = entry.get("timeout", CHECK_DEFAULT_TIMEOUT)
            if not isinstance(tid, str) or not _CHECK_ID.match(tid):
                raise ConfigError(f"{where}[{i}].id must match {_CHECK_ID.pattern}")
            if tid in {t.id for t in targets}:
                raise ConfigError(f"{where}: duplicate id {tid!r}")
            paths = _globs(entry.get("paths", _MISSING), f"{where}[{i}].paths", True)
            err = project_path_error(project)
            if err:
                raise ConfigError(f"{where}[{i}].project {project!r} {err}")
            if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
                raise ConfigError(f"{where}[{i}].timeout must be an integer >= 1")
            if project.lower() in {t.project.lower() for t in targets}:
                raise ConfigError(f"{where}[{i}].project {project!r} is already mapped by another target")
            targets.append(TestTargetDef(tid, paths, project, timeout))
    return TestsDef(tuple(targets), require_for, exempt, retry_failures, baseline, max_retry)


def stricter_tests_policy(a: TestsDef | None, b: TestsDef | None) -> tuple[bool, bool, int]:
    """(retry_failures, baseline, max_retry) where the stricter copy wins: retrying and baselining only excuse
    failures, so each is on only when both copies allow it, and the smaller `max_retry` wins. A missing copy counts
    as the defaults."""
    a, b = a or TestsDef(), b or TestsDef()
    return a.retry_failures and b.retry_failures, a.baseline and b.baseline, min(a.max_retry, b.max_retry)


def check_tests_id(checks: tuple[CheckDef, ...], tests: TestsDef | None, source: str) -> None:
    if tests is not None and any(c.id == TESTS_CHECK_ID for c in checks):
        raise ConfigError(f"{source}: checks: id {TESTS_CHECK_ID!r} is reserved for the targeted-tests check")


def _extend(base: tuple[str, ...], extra: tuple[str, ...]) -> tuple[str, ...]:
    return base + tuple(x for x in dict.fromkeys(extra) if x not in base)


_MISSING = object()


class _Table:
    """A TOML table with typed, located accessors."""

    def __init__(self, data: Any, source: str, path: str = "") -> None:
        self.data = data
        self.source = source
        self.path = path

    def _name(self, key: str = "") -> str:
        dotted = f"{self.path}.{key}" if self.path and key else (self.path or key)
        return f"{self.source}: {dotted}"

    def allow_keys(self, *keys: str) -> None:
        unknown = sorted(set(self.data) - set(keys))
        if unknown:
            where = f"[{self.path}]" if self.path else "top level"
            raise ConfigError(
                f"{self.source}: unknown key(s) in {where}: {', '.join(unknown)} (allowed: {', '.join(keys)})"
            )

    def table(self, key: str, required: bool = False) -> "_Table":
        value = self.data.get(key, _MISSING)
        if value is _MISSING:
            if required:
                raise ConfigError(f"{self._name(key)} is required")
            value = {}
        if not isinstance(value, dict):
            raise ConfigError(f"{self._name(key)} must be a table")
        return _Table(value, self.source, f"{self.path}.{key}" if self.path else key)

    def _get(self, key: str, default: Any, required: bool) -> Any:
        value = self.data.get(key, _MISSING)
        if value is _MISSING:
            if default is None and required:
                raise ConfigError(f"{self._name(key)} is required")
            return default
        return value

    def str(self, key: str, default: str | None, required: bool = True) -> Any:
        value = self._get(key, default, required)
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{self._name(key)} must be a non-empty string")
        return value

    def int(self, key: str, default: int | None, minimum: int | None = None) -> Any:
        value = self._get(key, default, True)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{self._name(key)} must be an integer")
        if minimum is not None and value < minimum:
            raise ConfigError(f"{self._name(key)} must be >= {minimum}, got {value}")
        return value

    def bool(self, key: str, default: bool) -> bool:
        value = self._get(key, default, True)
        if not isinstance(value, bool):
            raise ConfigError(f"{self._name(key)} must be true or false")
        return value

    def choice(self, key: str, choices: tuple[str, ...], default: str) -> str:
        value = self._get(key, default, True)
        if value not in choices:
            raise ConfigError(f"{self._name(key)} must be one of {', '.join(choices)}, got {value!r}")
        return value

    def str_list(self, key: str, default: tuple[str, ...]) -> tuple[str, ...]:
        value = self._get(key, default, True)
        if isinstance(value, tuple):
            return value
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            raise ConfigError(f"{self._name(key)} must be a list of non-empty strings")
        return tuple(value)
