"""A stateful in-memory stand-in for the GitHub REST/GraphQL API, used as a GitHubForge transport.

It also offers the same world helpers as FakeForge (add_item, push, seize, ...)
so the shared conformance suite can drive both. Nothing here touches the network.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from urllib.parse import parse_qs, urlsplit

from af_engine.forge import Check, claim_marker
from af_engine.github import HttpError

OWNER, NAME = "Shyam-Gupta", "winforms"
URL = f"https://github.com/{OWNER}/{NAME}"
REPO = f"repos/{OWNER}/{NAME}"
EPOCH = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)


def _user(login):
    if login.endswith("[bot]"):
        return {"login": login, "type": "Bot"}
    return {"login": login, "type": "User"}


class FakeGitHub:
    def __init__(self, login="af-bot"):
        self.login = login
        self.issues: dict[int, dict] = {}
        self.pulls: dict[int, dict] = {}
        self.comment_list: list[dict] = []
        self.branches: dict[str, str] = {}
        self.files: dict[tuple[int, str], list[dict]] = {}
        self.runs: dict[str, list[dict]] = {}
        self.statuses: dict[str, list[dict]] = {}
        self.protected: set[int] = set()
        self.faults: list[dict] = []
        self.log: list[tuple[str, str]] = []
        self.before_comment = None  # hook(number, body) run before a comment is stored
        self._n = 0
        self._cid = 1000
        self._clock = 0

    # Fault injection: `status=None` means no HTTP answer; `apply=True` performs the call first.

    def fail(self, method, pattern, status=None, apply=False, times=1, body=""):
        self.faults.append({"method": method, "re": re.compile(pattern), "status": status, "apply": apply,
                            "times": times, "body": body})

    def _fault(self, method, path):
        for f in self.faults:
            if f["method"] == method and f["re"].search(path) and (f["times"] is None or f["times"] > 0):
                if f["times"] is not None:
                    f["times"] -= 1
                return f
        return None

    def _now(self):
        self._clock += 1
        return (EPOCH + dt.timedelta(minutes=self._clock)).isoformat().replace("+00:00", "Z")

    def _num(self):
        self._n += 1
        return self._n

    # World helpers (same names as FakeForge)

    def add_item(self, title="item", labels=(), body="", author="someone", created=None, state="open"):
        n = self._num()
        self.issues[n] = {"number": n, "title": title, "body": body, "state": state, "user": _user(author),
                          "labels": [{"name": x} for x in labels], "assignees": [],
                          "created_at": created.isoformat() if created else self._now(), "updated_at": self._now()}
        return str(n)

    def push(self, branch, head):
        self.branches[branch] = head
        for p in self.pulls.values():
            if p["head"]["ref"] == branch and p["state"] == "open":
                p["head"]["sha"] = head

    def move_head(self, ref, head):
        self.push(self.pulls[int(ref)]["head"]["ref"], head)

    def seize(self, ref, other):
        self._store_comment(int(ref), other, claim_marker(other, "external"))
        self.issues[int(ref)]["assignees"] = [_user(other)]

    def post_as(self, ref, author, body):
        self._store_comment(int(ref), author, body)

    def merge_externally(self, ref, head=None):
        p = self.pulls[int(ref)]
        if head:
            p["head"]["sha"] = head
        p.update(state="closed", merged=True, merged_at=self._now(), merge_commit_sha="m" + p["head"]["sha"][1:])

    def close_change(self, ref):
        self.pulls[int(ref)]["state"] = "closed"

    def set_files(self, ref, files, head=None):
        p = self.pulls[int(ref)]
        self.files[(int(ref), head or p["head"]["sha"])] = [
            {"filename": f[0], "additions": f[1], "deletions": f[2], **({"previous_filename": f[3]} if len(f) > 3 else {})}
            for f in files]

    def set_checks(self, head, checks: list[Check]):
        self.runs[head] = [{"name": c.name, "status": c.status, "conclusion": c.conclusion, "head_sha": c.head}
                           for c in checks]

    def set_mergeable(self, ref, value):
        self.pulls[int(ref)]["mergeable"] = value

    def protect(self, ref):
        self.protected.add(int(ref))

    def body(self, ref):
        return self.pulls[int(ref)]["body"]

    def comment_bodies(self, ref):
        return [c["body"] for c in self.comment_list if c["issue"] == int(ref)]

    def writes(self):
        return [e for e in self.log if e[0] != "GET"]

    # Transport

    def rest(self, method, path, body=None):
        self.log.append((method, path))
        if path != "user" and not path.startswith(REPO + "/") and path != REPO:
            raise AssertionError(f"request outside the fork: {method} {path}")
        fault = self._fault(method, path)
        if fault and not fault["apply"]:
            raise HttpError(f"gh api failed (HTTP {fault['status']})", fault["status"], fault["body"])
        result = self._route(method, path, json.loads(json.dumps(body)) if body is not None else None)
        if fault:
            raise HttpError(f"gh api failed (HTTP {fault['status']})", fault["status"], fault["body"])
        return result

    def graphql(self, query, variables):
        self.log.append(("GRAPHQL", query.split("(")[0]))
        fault = self._fault("GRAPHQL", query)
        if fault and not fault["apply"]:
            raise HttpError("graphql failed", fault["status"])
        if "markPullRequestReadyForReview" not in query:
            raise AssertionError(f"unexpected graphql {query}")
        pull = next((p for p in self.pulls.values() if p["node_id"] == variables["id"]), None)
        if pull is None:
            raise HttpError("graphql: not found")
        pull["draft"] = False
        if fault:
            raise HttpError("graphql failed", fault["status"])
        return {"markPullRequestReadyForReview": {"pullRequest": {"isDraft": False,
                                                                  "headRefOid": pull["head"]["sha"]}}}

    def _err(self, status, message=""):
        raise HttpError(f"gh: {message} (HTTP {status})", status, json.dumps({"message": message}))

    def _store_comment(self, number, author, text):
        self._cid += 1
        self.comment_list.append({"id": self._cid, "issue": number, "user": _user(author), "body": text,
                                  "created_at": self._now(), "updated_at": self._now()})
        return self.comment_list[-1]

    def _page(self, entries, q):
        per, page = int(q.get("per_page", ["30"])[0]), int(q.get("page", ["1"])[0])
        return entries[(page - 1) * per: page * per]

    def _pull_as_issue(self, p):
        return {"number": p["number"], "title": p["title"], "body": p["body"], "state": p["state"],
                "user": p["user"], "labels": p["labels"], "assignees": [], "created_at": p["created_at"],
                "updated_at": p["created_at"], "pull_request": {"url": "x"}}

    def _route(self, method, path, body):
        parts = urlsplit(path)
        q = parse_qs(parts.query)
        segs = parts.path.split("/")
        if parts.path == "user":
            return _user(self.login)
        rest = segs[3:]
        if rest == ["issues"] and method == "GET":
            entries = [*self.issues.values(), *(self._pull_as_issue(p) for p in self.pulls.values())]
            state = q.get("state", ["open"])[0]
            want = set(q["labels"][0].split(",")) if "labels" in q else set()
            entries = [e for e in entries if (state == "all" or e["state"] == state)
                       and want <= {x["name"] for x in e["labels"]}]
            entries.sort(key=lambda e: (e["created_at"], e["number"]))
            return self._page(entries, q)
        if rest[:1] == ["issues"] and len(rest) >= 2:
            n = int(rest[1])
            if n not in self.issues and n not in self.pulls:
                self._err(404, "Not Found")
            if len(rest) == 2:
                if n in self.pulls:
                    return self._pull_as_issue(self.pulls[n])
                issue = self.issues[n]
                if method == "PATCH":
                    issue.update({k: v for k, v in body.items() if k in ("state", "state_reason")})
                return issue
            if rest[2] == "comments":
                if method == "POST":
                    if self.before_comment:
                        self.before_comment(n, body["body"])
                    if len(body["body"]) > 65536:
                        self._err(422, "body is too long")
                    return self._store_comment(n, self.login, body["body"])
                return self._page([c for c in self.comment_list if c["issue"] == n], q)
            if rest[2] == "assignees":
                issue = self.issues[n]
                names = body["assignees"]
                if method == "POST":
                    issue["assignees"] += [_user(x) for x in names]
                else:
                    issue["assignees"] = [a for a in issue["assignees"] if a["login"] not in names]
                return issue
        if rest == ["pulls"]:
            if method == "GET":
                state = q.get("state", ["open"])[0]
                head = q.get("head", [None])[0]
                found = [p for p in self.pulls.values()
                         if (state == "all" or p["state"] == state)
                         and (head is None or f"{OWNER}:{p['head']['ref']}" == head)]
                return self._page(found, q)
            branch = body["head"]
            if any(p["head"]["ref"] == branch and p["state"] == "open" for p in self.pulls.values()):
                self._err(422, f"A pull request already exists for {OWNER}:{branch}.")
            if branch not in self.branches:
                self._err(422, "Validation Failed: head invalid")
            if len(body["body"]) > 65536:
                self._err(422, "body is too long")
            n = self._num()
            self.pulls[n] = {"number": n, "node_id": f"PR_{n}", "title": body["title"], "body": body["body"],
                             "state": "open", "draft": body.get("draft", False), "user": _user(self.login),
                             "labels": [], "head": {"ref": branch, "sha": self.branches[branch]},
                             "base": {"ref": body["base"]}, "merged": False, "merged_at": None,
                             "merge_commit_sha": None, "mergeable": True, "created_at": self._now()}
            return self.pulls[n]
        if rest[:1] == ["pulls"] and len(rest) >= 2:
            n = int(rest[1])
            if n not in self.pulls:
                self._err(404, "Not Found")
            p = self.pulls[n]
            if len(rest) == 2:
                return p
            if rest[2] == "files":
                key = (n, p["head"]["sha"])
                return self._page(self.files.get(key, []), q)
            if rest[2] == "merge" and method == "PUT":
                if p["merged"] or p["state"] != "open":
                    self._err(405, "Pull Request is not mergeable")
                if body.get("sha") != p["head"]["sha"]:
                    self._err(409, "Head branch was modified. Review and try the merge again.")
                if p["draft"] or n in self.protected or p["mergeable"] is False:
                    self._err(405, "Pull Request is not mergeable")
                self.merge_externally(str(n))
                return {"merged": True, "sha": p["merge_commit_sha"], "message": "merged"}
        if rest[:1] == ["commits"] and len(rest) == 3:
            sha = rest[1]
            if rest[2] == "check-runs":
                runs = self.runs.get(sha, [])
                return {"total_count": len(runs), "check_runs": self._page(runs, q)}
            if rest[2] == "status":
                return {"state": "success", "statuses": self.statuses.get(sha, [])}
        raise AssertionError(f"unrouted {method} {path}")
