"""GitHub adapter for `EngineForge`, over an injectable transport (E2).

`GhTransport` runs `gh api --hostname github.com`, which owns authentication, so
this module never reads or passes a token. Mapping of failed writes: 409 and a
422 that reports a conflict -> CONFLICT, any other 4xx -> REFUSED, 5xx, timeouts
and calls with no answer -> AMBIGUOUS. A write whose outcome is ambiguous is
settled by re-reading the forge where that is possible.

GitHub has no compare-and-set for claims (`work.claim_atomic` is absent).
A claim is a comment carrying a hidden marker; the earliest unreleased marker
authored by the login it names wins, and the assignee is informational only.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import re
import subprocess
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import quote, urlencode

from . import config as cfg
from .forge import (
    CLOSE_REASONS, MERGE_METHODS, Change, Check, Comment, ForgeError, Outcome, WorkItem, cap_body, check_op_id,
    claim_marker, live_claims, owner_from, release_marker, same_login,
)

HOST = "github.com"
GH_TIMEOUT = 60.0
PAGE = 100
MAX_PAGES = 10
FILE_PAGES = 30  # GitHub lists at most 3000 files of a pull request
_URL = re.compile(r"https://github\.com/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<name>[A-Za-z0-9_.-]+?)(?:\.git)?/?",
                  re.IGNORECASE)
_SHA = re.compile(r"^[0-9a-f]{40}$")
_BRANCH = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")

READY_MUTATION = ("mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id})"
                  "{pullRequest{isDraft headRefOid}}}")


class HttpError(ForgeError):
    """A failed call. `status` is the HTTP status, or None when there was no HTTP answer."""

    def __init__(self, message: str, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class Transport(Protocol):
    def rest(self, method: str, path: str, body: Mapping | None = None) -> Any:
        """Parsed JSON answer (None when empty); raises HttpError on failure."""

    def graphql(self, query: str, variables: Mapping) -> dict:
        """The answer's `data`; raises ForgeError when it has errors or the call fails."""


class GhTransport:
    def __init__(self, hostname: str = HOST, timeout: float = GH_TIMEOUT,
                 run: Callable[..., subprocess.CompletedProcess] = subprocess.run):
        self.hostname, self.timeout, self.run = hostname, timeout, run

    def rest(self, method: str, path: str, body: Mapping | None = None) -> Any:
        return self._gh(["--method", method, path], body)

    def graphql(self, query: str, variables: Mapping) -> dict:
        answer = self._gh(["graphql"], {"query": query, "variables": dict(variables)})
        if not isinstance(answer, dict) or answer.get("errors") or not isinstance(answer.get("data"), dict):
            errors = answer.get("errors") if isinstance(answer, dict) else None
            message = errors[0].get("message") if errors and isinstance(errors[0], dict) else "no data"
            raise ForgeError(f"graphql: {str(message)[:200]}")
        return answer["data"]

    def _gh(self, args: list[str], body: Mapping | None) -> Any:
        argv = ["gh", "api", "--hostname", self.hostname, *args]
        if body is not None:
            argv += ["--input", "-"]
        try:
            done = self.run(argv, input="" if body is None else json.dumps(body), capture_output=True, text=True,
                            encoding="utf-8", timeout=self.timeout, check=False)
        except subprocess.TimeoutExpired as e:
            raise HttpError(f"gh api timed out after {self.timeout:g}s") from e
        except OSError as e:
            raise HttpError(f"gh could not run: {e}") from e
        if done.returncode != 0:
            stderr = (done.stderr or "").strip()
            status = re.search(r"\bHTTP (\d{3})\b", stderr)
            reason = stderr.splitlines()[0][:200] if stderr else f"exit {done.returncode}"
            raise HttpError(f"gh api failed: {reason}", int(status[1]) if status else None, (done.stdout or "")[:2000])
        text = (done.stdout or "").strip()
        try:
            return json.loads(text) if text else None
        except ValueError as e:
            raise ForgeError("gh api answered with text that is not JSON") from e


def failed_outcome(error: ForgeError) -> Outcome:
    status = getattr(error, "status", None)
    if status == 409:
        return Outcome.CONFLICT
    if status == 422:
        text = f"{error} {getattr(error, 'body', '')}".lower()
        return Outcome.CONFLICT if ("already exists" in text or "conflict" in text) else Outcome.REFUSED
    if status is not None and 400 <= status < 500:
        return Outcome.REFUSED
    return Outcome.AMBIGUOUS


def _read(method):
    """An answer missing a field the forge always sends is unknown, never empty."""

    @functools.wraps(method)
    def wrapper(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as e:
            raise ForgeError(f"could not read the forge's answer: {e!r}") from e

    return wrapper


def _number(ref: str) -> int:
    if not isinstance(ref, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", ref):
        raise ValueError(f"not a GitHub issue or pull request number: {ref!r}")
    return int(ref)


def _time(text: str) -> dt.datetime:
    t = dt.datetime.fromisoformat(text)
    return (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc)


def _actor(user: Mapping | None) -> str:
    user = user or {}
    login = user.get("login") or ""
    bot = "Bot" in (user.get("type"), user.get("__typename"))
    return f"{login}[bot]" if bot and login and not login.endswith("[bot]") else login


def _labels(entry: Mapping) -> frozenset[str]:
    return frozenset(label["name"] for label in entry.get("labels") or ())


def _change(pull: Mapping) -> Change:
    merged = bool(pull.get("merged_at")) or pull.get("merged") is True
    head = pull["head"]["sha"]
    return Change(
        ref=str(pull["number"]), head=head, base=pull["base"]["ref"], branch=pull["head"]["ref"],
        draft=bool(pull.get("draft")), state="merged" if merged else pull["state"], author=_actor(pull.get("user")),
        labels=_labels(pull), merged_head=head if merged else None,
        merge_commit=pull.get("merge_commit_sha") if merged else None,
        mergeable=pull.get("mergeable") if isinstance(pull.get("mergeable"), bool) else None,
        title=pull.get("title") or "",
    )


def _item(issue: Mapping) -> WorkItem:
    return WorkItem(ref=str(issue["number"]), title=issue.get("title") or "", body=issue.get("body") or "",
                    labels=_labels(issue), state=issue["state"],
                    assignees=tuple(_actor(u) for u in issue.get("assignees") or ()),
                    author=_actor(issue.get("user")), created=_time(issue["created_at"]))


def _comment(entry: Mapping) -> Comment:
    return Comment(id=int(entry["id"]), author=_actor(entry.get("user")), created=_time(entry["created_at"]),
                   body=entry.get("body") or "")


def parse_repo_url(url: str) -> tuple[str, str]:
    m = _URL.fullmatch(url.strip()) if isinstance(url, str) else None
    if not m or m["name"] in (".", ".."):
        raise ForgeError(f"not a github.com repository URL: {url!r}")
    return m["owner"], m["name"]


class GitHubForge:
    """One github.com repository from the config allowlist. Refs are issue and pull request numbers as text."""

    def __init__(self, url: str, allow: tuple[str, ...], transport: Transport | None = None,
                 expected_identity: str | None = None):
        refusal = cfg.write_refusal(url, allow)
        if refusal:
            raise ForgeError(f"refusing to use forge: {refusal}")
        self.owner_name, self.name = parse_repo_url(url)
        self.url = url
        self.transport = transport or GhTransport(HOST)
        self.expected_identity = expected_identity
        self._repo = f"repos/{self.owner_name}/{self.name}"
        self._login: str | None = None

    @classmethod
    def from_config(cls, forge: cfg.ForgeConfig, transport: Transport | None = None) -> "GitHubForge":
        return cls(forge.url, forge.allow, transport, forge.identity)

    def capabilities(self) -> frozenset[str]:
        return frozenset({"merge.exact_head", "merge.server_policies"})

    # Transport wrappers

    def _get(self, path: str) -> Any:
        return self.transport.rest("GET", path)

    def _write(self, method: str, path: str, body: Mapping | None) -> tuple[Outcome, Any]:
        if not path.startswith(self._repo + "/"):
            raise ForgeError(f"refusing write outside {self._repo}: {path}")
        try:
            return Outcome.OK, self.transport.rest(method, path, body)
        except ForgeError as e:
            return failed_outcome(e), None

    def _pages(self, path: str, query: Mapping, pages: int = MAX_PAGES, key: str | None = None) -> list:
        """Every entry, or ForgeError when the bound is reached: a partial listing is never an answer."""
        entries: list = []
        for page in range(1, pages + 1):
            answer = self._get(f"{path}?{urlencode({**query, 'per_page': PAGE, 'page': page})}")
            batch = answer[key] if key else answer
            if not isinstance(batch, list):
                raise ForgeError(f"{path} did not answer with a list")
            entries += batch
            if len(batch) < PAGE:
                return entries
        raise ForgeError(f"{path} has more than {pages * PAGE} entries")

    # Reads

    @_read
    def identity(self) -> str:
        if self._login is None:
            login = _actor(self._get("user"))
            if not login:
                raise ForgeError("forge did not report the signed-in login")
            if self.expected_identity and not same_login(login, self.expected_identity):
                raise ForgeError(f"signed in as {login!r}, but [forge] identity is {self.expected_identity!r}")
            self._login = login
        return self._login

    @_read
    def items(self, label: str, state: str = "open") -> list[WorkItem]:
        if state not in ("open", "closed", "all"):
            raise ValueError(f"bad state {state!r}")
        entries = self._pages(f"{self._repo}/issues",
                              {"state": state, "labels": label, "sort": "created", "direction": "asc"})
        found = [_item(e) for e in entries if "pull_request" not in e]
        return sorted(found, key=lambda i: (i.created, int(i.ref)))

    @_read
    def item(self, ref: str) -> WorkItem:
        issue = self._get(f"{self._repo}/issues/{_number(ref)}")
        if "pull_request" in issue:
            raise ForgeError(f"#{ref} is a pull request, not a work item")
        return _item(issue)

    @_read
    def comments(self, ref: str) -> list[Comment]:
        entries = self._pages(f"{self._repo}/issues/{_number(ref)}/comments", {}, pages=30)
        return sorted((_comment(e) for e in entries), key=lambda c: c.id)

    def owner(self, ref: str) -> str | None:
        return owner_from(self.comments(ref))

    @_read
    def change(self, ref: str) -> Change:
        return _change(self._pull(ref))

    def _pull(self, ref: str) -> dict:
        pull = self._get(f"{self._repo}/pulls/{_number(ref)}")
        if not isinstance(pull, dict):
            raise ForgeError(f"pull request {ref} did not answer with an object")
        return pull

    @_read
    def find_change(self, branch: str) -> Change | None:
        if not _BRANCH.match(branch):
            raise ValueError(f"bad branch name {branch!r}")
        pulls = self._pages(f"{self._repo}/pulls", {"state": "all", "head": f"{self.owner_name}:{branch}"})
        found = [_change(p) for p in pulls if p["head"]["ref"] == branch]
        opened = [c for c in found if c.state == "open"]
        if len(opened) > 1:
            raise ForgeError(f"more than one open pull request for {branch}")
        if opened:
            return opened[0]
        return max(found, key=lambda c: int(c.ref)) if found else None

    @_read
    def changed_files(self, ref: str, head: str) -> list[tuple[str, int, int]]:
        if self.change(ref).head != head:
            raise ForgeError(f"change {ref} is no longer at {head}")
        entries = self._pages(f"{self._repo}/pulls/{_number(ref)}/files", {}, pages=FILE_PAGES)
        if self.change(ref).head != head:
            raise ForgeError(f"change {ref} moved while its files were read")
        files: list[tuple[str, int, int]] = []
        for e in entries:
            files.append((e["filename"], int(e["additions"]), int(e["deletions"])))
            if e.get("previous_filename"):
                # A rename touches its old path too; the gate must see both.
                files.append((e["previous_filename"], 0, 0))
        return files

    @_read
    def checks(self, head: str) -> list[Check]:
        if not _SHA.match(head):
            raise ValueError(f"not a commit SHA: {head!r}")
        runs = self._pages(f"{self._repo}/commits/{head}/check-runs", {}, key="check_runs")
        out = [Check(r["name"], r["status"], r.get("conclusion"), r["head_sha"]) for r in runs]
        combined = self._get(f"{self._repo}/commits/{head}/status")
        for s in combined["statuses"]:
            state = s["state"]
            if state == "pending":
                out.append(Check(s["context"], "in_progress", None, head))
            else:
                out.append(Check(s["context"], "completed", "success" if state == "success" else "failure", head))
        return out

    # Writes

    def comment(self, ref: str, body: str) -> Outcome:
        return self._write("POST", f"{self._repo}/issues/{_number(ref)}/comments", {"body": cap_body(body)})[0]

    def _me(self, claimant: str) -> bool:
        try:
            return same_login(self.identity(), claimant)
        except ForgeError:
            return False

    def claim(self, ref: str, claimant: str, op_id: str) -> Outcome:
        check_op_id(op_id)
        if not self._me(claimant):
            return Outcome.REFUSED  # a marker is honored only from its holder's own login
        try:
            holder = self.owner(ref)
        except ForgeError:
            return Outcome.REFUSED  # nothing written
        if holder is not None:
            return Outcome.OK if same_login(holder, claimant) else Outcome.CONFLICT
        text = f"Claimed by the agent factory engine ({claimant}).\n\n{claim_marker(claimant, op_id)}"
        posted = self.comment(ref, text)
        if posted in (Outcome.CONFLICT, Outcome.REFUSED):
            return posted
        try:
            comments = self.comments(ref)
        except ForgeError:
            return Outcome.AMBIGUOUS
        live = live_claims(comments)
        mine = [c for c in live if same_login(c.holder, claimant) and c.op == op_id]
        if not mine:
            return Outcome.AMBIGUOUS  # the marker may still appear
        if not same_login(live[0].holder, claimant):
            # Someone claimed first: the earliest marker wins, so withdraw ours.
            self._post_release(ref, claimant, op_id)
            return Outcome.CONFLICT
        self._write("POST", f"{self._repo}/issues/{_number(ref)}/assignees", {"assignees": [claimant]})
        return Outcome.OK

    def _post_release(self, ref: str, claimant: str, op_id: str) -> Outcome:
        text = f"Released by the agent factory engine ({claimant}).\n\n{release_marker(claimant, op_id)}"
        return self.comment(ref, text)

    def release(self, ref: str, claimant: str, op_id: str) -> Outcome:
        check_op_id(op_id)
        if not self._me(claimant):
            return Outcome.REFUSED
        try:
            held = any(same_login(c.holder, claimant) for c in live_claims(self.comments(ref)))
        except ForgeError:
            return Outcome.REFUSED
        if held:
            posted = self._post_release(ref, claimant, op_id)
            if posted is not Outcome.OK:
                if posted is not Outcome.AMBIGUOUS:
                    return posted
                try:
                    if any(same_login(c.holder, claimant) for c in live_claims(self.comments(ref))):
                        return Outcome.AMBIGUOUS
                except ForgeError:
                    return Outcome.AMBIGUOUS
        self._write("DELETE", f"{self._repo}/issues/{_number(ref)}/assignees", {"assignees": [claimant]})
        return Outcome.OK

    def open_change(self, branch: str, base: str, title: str, body: str, draft: bool = True,
                    item: str | None = None) -> tuple[Outcome, str | None]:
        if not _BRANCH.match(branch) or not _BRANCH.match(base):
            return Outcome.REFUSED, None
        try:
            existing = self.find_change(branch)
        except ForgeError:
            return Outcome.REFUSED, None
        if existing is not None and existing.state == "open":
            return Outcome.OK, existing.ref
        if item is not None:
            body = f"{body}\n\nWork item: #{_number(item)}"
        outcome, answer = self._write("POST", f"{self._repo}/pulls",
                                      {"title": title, "head": branch, "base": base, "body": cap_body(body),
                                       "draft": draft})
        if outcome is Outcome.OK:
            number = answer.get("number") if isinstance(answer, dict) else None
            if isinstance(number, int):
                return Outcome.OK, str(number)
            outcome = Outcome.AMBIGUOUS
        if outcome in (Outcome.AMBIGUOUS, Outcome.CONFLICT):
            try:
                found = self.find_change(branch)
            except ForgeError:
                return Outcome.AMBIGUOUS, None
            if found is not None and found.state == "open":
                return Outcome.OK, found.ref
        return outcome, None

    def mark_ready(self, ref: str, head: str) -> Outcome:
        try:
            pull = self._pull(ref)
            current = _change(pull)
            node = pull["node_id"]
        except (ForgeError, KeyError, TypeError, ValueError):
            return Outcome.REFUSED
        if current.state != "open":
            return Outcome.REFUSED
        if current.head != head:
            return Outcome.CONFLICT
        if not current.draft:
            return Outcome.OK
        try:
            answer = self.transport.graphql(READY_MUTATION, {"id": node})
            if answer["markPullRequestReadyForReview"]["pullRequest"]["isDraft"] is False:
                return Outcome.OK
        except (ForgeError, KeyError, TypeError):
            pass
        try:
            return Outcome.OK if not self.change(ref).draft else Outcome.AMBIGUOUS
        except ForgeError:
            return Outcome.AMBIGUOUS

    def merge(self, ref: str, head: str, method: str = "squash") -> Outcome:
        if method not in MERGE_METHODS or not _SHA.match(head):
            return Outcome.REFUSED
        try:
            current = self.change(ref)
        except ForgeError:
            return Outcome.REFUSED
        if current.state == "merged":
            return Outcome.OK if current.merged_head == head else Outcome.CONFLICT
        if current.state != "open":
            return Outcome.REFUSED
        if current.head != head:
            return Outcome.CONFLICT
        # `sha` makes GitHub refuse (409) if the head moved; branch protection still applies (405).
        outcome, _ = self._write("PUT", f"{self._repo}/pulls/{_number(ref)}/merge",
                                 {"sha": head, "merge_method": method})
        if outcome in (Outcome.CONFLICT, Outcome.REFUSED):
            return outcome
        # Merged only once the merged head is observed.
        try:
            after = self.change(ref)
        except ForgeError:
            return Outcome.AMBIGUOUS
        if after.state == "merged":
            return Outcome.OK if after.merged_head == head else Outcome.CONFLICT
        return Outcome.AMBIGUOUS

    def close(self, ref: str, reason: str = "completed") -> Outcome:
        if reason not in CLOSE_REASONS:
            return Outcome.REFUSED
        try:
            if self.item(ref).state == "closed":
                return Outcome.OK
        except ForgeError:
            return Outcome.REFUSED
        outcome, _ = self._write("PATCH", f"{self._repo}/issues/{_number(ref)}",
                                 {"state": "closed", "state_reason": reason})
        if outcome is Outcome.AMBIGUOUS:
            try:
                return Outcome.OK if self.item(ref).state == "closed" else Outcome.AMBIGUOUS
            except ForgeError:
                return Outcome.AMBIGUOUS
        return outcome
