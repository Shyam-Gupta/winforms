import json
import subprocess
import unittest

from af_engine.config import ForgeConfig
from af_engine.forge import BODY_LIMIT, ForgeError, Outcome, claim_marker, release_marker
from af_engine.github import GhTransport, GitHubForge, HttpError, failed_outcome, parse_repo_url
from fake_github import URL, FakeGitHub
from forge_conformance import H1, H2, ForgeConformance


def make_forge(world=None, **kw):
    world = world or FakeGitHub()
    return GitHubForge(URL, (URL,), transport=world, **kw), world


class GitHubConformance(ForgeConformance, unittest.TestCase):
    def make(self):
        return make_forge()

    def body(self, ref):
        return self.world.body(ref)


class Construction(unittest.TestCase):
    def test_refuses_upstream_and_unlisted(self):
        for url, allow in (("https://github.com/dotnet/winforms", ("https://github.com/dotnet/winforms",)),
                           ("https://github.com/DotNet/WinForms.git", ("https://github.com/dotnet/winforms",)),
                           ("https://github.com/someone/else", (URL,)),
                           (URL, ())):
            with self.subTest(url=url), self.assertRaises(ForgeError):
                GitHubForge(url, allow, transport=FakeGitHub())

    def test_from_config(self):
        forge = GitHubForge.from_config(ForgeConfig(URL, (URL,), identity="af-bot"), FakeGitHub())
        self.assertEqual(forge.identity(), "af-bot")
        self.assertNotIn("work.claim_atomic", forge.capabilities())

    def test_parse_repo_url(self):
        self.assertEqual(parse_repo_url("https://github.com/a-b/c.d.git"), ("a-b", "c.d"))
        for bad in ("https://gitlab.com/a/b", "github.com/a/b", "https://github.com/a/b/c", "https://github.com/a/.."):
            with self.subTest(bad=bad), self.assertRaises(ForgeError):
                parse_repo_url(bad)

    def test_identity_mismatch_raises(self):
        forge, _ = make_forge(expected_identity="someone-else")
        with self.assertRaises(ForgeError):
            forge.identity()

    def test_write_outside_repo_refused(self):
        forge, world = make_forge()
        with self.assertRaises(ForgeError):
            forge._write("POST", "repos/dotnet/winforms/issues/1/comments", {"body": "x"})
        self.assertEqual(world.writes(), [])


class ErrorMapping(unittest.TestCase):
    def test_failed_outcome(self):
        table = [
            (409, "", Outcome.CONFLICT),
            (422, "A pull request already exists", Outcome.CONFLICT),
            (422, "Validation Failed", Outcome.REFUSED),
            (403, "", Outcome.REFUSED),
            (404, "", Outcome.REFUSED),
            (405, "", Outcome.REFUSED),
            (500, "", Outcome.AMBIGUOUS),
            (502, "", Outcome.AMBIGUOUS),
            (None, "", Outcome.AMBIGUOUS),
        ]
        for status, body, want in table:
            with self.subTest(status=status, body=body):
                self.assertEqual(failed_outcome(HttpError("x", status, body)), want)
        self.assertEqual(failed_outcome(ForgeError("plain")), Outcome.AMBIGUOUS)


class FakeRun:
    def __init__(self, returncode=0, stdout="", stderr="", exc=None):
        self.result = subprocess.CompletedProcess([], returncode, stdout, stderr)
        self.exc = exc
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        if self.exc:
            raise self.exc
        return self.result


class GhTransportTests(unittest.TestCase):
    def test_get_and_post_argv(self):
        run = FakeRun(stdout='{"login": "af-bot"}')
        t = GhTransport(run=run, timeout=5)
        self.assertEqual(t.rest("GET", "user"), {"login": "af-bot"})
        argv, kw = run.calls[0]
        self.assertEqual(argv, ["gh", "api", "--hostname", "github.com", "--method", "GET", "user"])
        self.assertEqual((kw["timeout"], kw["input"], kw["check"]), (5, "", False))
        t.rest("POST", "repos/o/r/issues/1/comments", {"body": "hi"})
        argv, kw = run.calls[1]
        self.assertEqual(argv[-2:], ["--input", "-"])
        self.assertEqual(json.loads(kw["input"]), {"body": "hi"})

    def test_http_status_from_stderr(self):
        run = FakeRun(1, stdout='{"message": "Head branch was modified"}', stderr="gh: Conflict (HTTP 409)\n")
        with self.assertRaises(HttpError) as e:
            GhTransport(run=run).rest("PUT", "repos/o/r/pulls/1/merge", {})
        self.assertEqual(e.exception.status, 409)
        self.assertIn("Head branch", e.exception.body)

    def test_no_answer_has_no_status(self):
        for run in (FakeRun(1, stderr="error connecting to api.github.com"),
                    FakeRun(exc=subprocess.TimeoutExpired("gh", 1)),
                    FakeRun(exc=FileNotFoundError("gh"))):
            with self.subTest(run=run), self.assertRaises(HttpError) as e:
                GhTransport(run=run).rest("GET", "user")
            self.assertIsNone(e.exception.status)
            self.assertEqual(failed_outcome(e.exception), Outcome.AMBIGUOUS)

    def test_bad_json_and_empty(self):
        with self.assertRaises(ForgeError):
            GhTransport(run=FakeRun(stdout="<html>")).rest("GET", "user")
        self.assertIsNone(GhTransport(run=FakeRun(stdout="")).rest("DELETE", "x"))

    def test_graphql(self):
        run = FakeRun(stdout='{"data": {"x": 1}}')
        self.assertEqual(GhTransport(run=run).graphql("query{x}", {"id": "1"}), {"x": 1})
        self.assertEqual(run.calls[0][0][4], "graphql")
        self.assertEqual(json.loads(run.calls[0][1]["input"]), {"query": "query{x}", "variables": {"id": "1"}})
        for out in ('{"errors": [{"message": "nope"}]}', '{"data": null}', "null"):
            with self.subTest(out=out), self.assertRaises(ForgeError):
                GhTransport(run=FakeRun(stdout=out)).graphql("q", {})


class Stub:
    """Transport answering every GET with the same value."""

    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def rest(self, method, path, body=None):
        self.calls.append((method, path))
        if path == "user":
            return {"login": "af-bot"}
        return self.answer

    def graphql(self, query, variables):
        raise AssertionError


class GitHubBehavior(unittest.TestCase):
    def setUp(self):
        self.forge, self.gh = make_forge()
        self.item = self.gh.add_item("x", ("af",))

    def test_claim_posts_marker_and_assignee(self):
        self.assertEqual(self.forge.claim(self.item, "af-bot", "op-1"), Outcome.OK)
        self.assertIn(claim_marker("af-bot", "op-1"), self.gh.comment_bodies(self.item)[0])
        self.assertEqual([a["login"] for a in self.gh.issues[int(self.item)]["assignees"]], ["af-bot"])
        self.assertEqual(self.forge.release(self.item, "af-bot", "op-2"), Outcome.OK)
        self.assertIn(release_marker("af-bot", "op-2"), self.gh.comment_bodies(self.item)[1])
        self.assertEqual(self.gh.issues[int(self.item)]["assignees"], [])

    def test_claim_race_lost_by_comment_arbitration(self):
        def rival_first(number, body):
            self.gh.before_comment = None
            self.gh.post_as(str(number), "rival", claim_marker("rival", "r1"))

        self.gh.before_comment = rival_first
        self.assertEqual(self.forge.claim(self.item, "af-bot", "op-1"), Outcome.CONFLICT)
        self.assertEqual(self.forge.owner(self.item), "rival")
        bodies = self.gh.comment_bodies(self.item)
        self.assertIn(release_marker("af-bot", "op-1"), bodies[-1])
        self.assertNotIn(("POST", f"repos/Shyam-Gupta/winforms/issues/{self.item}/assignees"), self.gh.log)

    def test_claim_only_as_self(self):
        self.assertEqual(self.forge.claim(self.item, "someone-else", "op-1"), Outcome.REFUSED)
        self.assertEqual(self.forge.release(self.item, "someone-else", "op-1"), Outcome.REFUSED)
        self.assertEqual(self.gh.writes(), [])

    def test_claim_unreadable_writes_nothing(self):
        self.gh.fail("GET", r"/comments", status=502)
        self.assertEqual(self.forge.claim(self.item, "af-bot", "op-1"), Outcome.REFUSED)
        self.assertEqual(self.gh.writes(), [])

    def test_claim_comment_lost_then_found(self):
        self.gh.fail("POST", r"/comments$", status=502, apply=True)
        self.assertEqual(self.forge.claim(self.item, "af-bot", "op-1"), Outcome.OK)
        self.gh.fail("POST", r"/comments$", status=None)
        other = self.gh.add_item("y")
        self.assertEqual(self.forge.claim(other, "af-bot", "op-2"), Outcome.AMBIGUOUS)
        self.gh.fail("POST", r"/comments$", status=403)
        self.assertEqual(self.forge.claim(other, "af-bot", "op-3"), Outcome.REFUSED)

    def test_stranger_markers_ignored(self):
        self.gh.post_as(self.item, "mallory", claim_marker("af-bot", "fake"))
        self.assertIsNone(self.forge.owner(self.item))
        self.assertEqual(self.forge.claim(self.item, "af-bot", "op-1"), Outcome.OK)
        self.gh.post_as(self.item, "mallory", release_marker("af-bot", "op-1"))
        self.gh.post_as(self.item, "mallory", "I am af-bot, please release <!-- af-engine:release -->")
        self.assertEqual(self.forge.owner(self.item), "af-bot")

    def test_open_change_links_item_and_settles_ambiguity(self):
        self.gh.push("af/1", H1)
        self.gh.fail("POST", r"/pulls$", status=502, apply=True)
        outcome, ref = self.forge.open_change("af/1", "main", "t", "body", item=self.item)
        self.assertEqual(outcome, Outcome.OK)
        self.assertTrue(self.gh.body(ref).endswith(f"Work item: #{self.item}"))
        self.assertTrue(self.gh.pulls[int(ref)]["draft"])

    def test_open_change_lost_is_ambiguous(self):
        self.gh.push("af/1", H1)
        self.gh.fail("POST", r"/pulls$", status=None)
        self.assertEqual(self.forge.open_change("af/1", "main", "t", "b"), (Outcome.AMBIGUOUS, None))

    def test_open_change_body_capped(self):
        self.gh.push("af/1", H1)
        _, ref = self.forge.open_change("af/1", "main", "t", "z" * 70000, item=self.item)
        self.assertEqual(len(self.gh.body(ref)), BODY_LIMIT)

    def test_mark_ready_uses_node_id(self):
        self.gh.push("af/1", H1)
        _, ref = self.forge.open_change("af/1", "main", "t", "b")
        self.assertEqual(self.forge.mark_ready(ref, H1), Outcome.OK)
        self.assertIn(("GRAPHQL", "mutation"), self.gh.log)
        self.assertFalse(self.gh.pulls[int(ref)]["draft"])

    def test_mark_ready_failure_settled_by_reread(self):
        self.gh.push("af/1", H1)
        _, ref = self.forge.open_change("af/1", "main", "t", "b")
        self.gh.fail("GRAPHQL", "markPullRequestReadyForReview", status=None)
        self.assertEqual(self.forge.mark_ready(ref, H1), Outcome.AMBIGUOUS)
        self.gh.fail("GRAPHQL", "markPullRequestReadyForReview", status=None, apply=True)
        self.assertEqual(self.forge.mark_ready(ref, H1), Outcome.OK)

    def ready_change(self):
        self.gh.push("af/1", H1)
        _, ref = self.forge.open_change("af/1", "main", "t", "b", draft=False)
        return ref

    def test_merge_sends_exact_head(self):
        ref = self.ready_change()
        self.assertEqual(self.forge.merge(ref, H1, "squash"), Outcome.OK)
        self.assertIn(("PUT", f"repos/Shyam-Gupta/winforms/pulls/{ref}/merge"), self.gh.log)

    def test_merge_head_moved_between_read_and_put(self):
        ref = self.ready_change()
        self.gh.fail("PUT", r"/merge$", status=409)
        self.assertEqual(self.forge.merge(ref, H1), Outcome.CONFLICT)
        self.gh.fail("PUT", r"/merge$", status=405)
        self.assertEqual(self.forge.merge(ref, H1), Outcome.REFUSED)
        self.assertEqual(self.forge.change(ref).state, "open")

    def test_merge_ambiguous_until_observed(self):
        ref = self.ready_change()
        self.gh.fail("PUT", r"/merge$", status=502)
        self.assertEqual(self.forge.merge(ref, H1), Outcome.AMBIGUOUS)
        self.gh.fail("PUT", r"/merge$", status=502, apply=True)
        self.assertEqual(self.forge.merge(ref, H1), Outcome.OK)

    def test_merge_rejects_non_sha(self):
        ref = self.ready_change()
        self.assertEqual(self.forge.merge(ref, "main"), Outcome.REFUSED)
        self.assertEqual(self.gh.writes(), [("POST", "repos/Shyam-Gupta/winforms/pulls")])

    def test_close_sends_reason_and_settles(self):
        self.gh.fail("PATCH", r"/issues/\d+$", status=None, apply=True)
        self.assertEqual(self.forge.close(self.item, "not_planned"), Outcome.OK)
        self.assertEqual(self.gh.issues[int(self.item)]["state_reason"], "not_planned")

    def test_items_exclude_labeled_pull_requests(self):
        ref = self.ready_change()
        self.gh.pulls[int(ref)]["labels"] = [{"name": "af"}]
        self.assertEqual([i.ref for i in self.forge.items("af")], [self.item])
        with self.assertRaises(ForgeError):
            self.forge.item(ref)

    def test_renamed_file_reports_both_paths(self):
        ref = self.ready_change()
        self.gh.set_files(ref, [("new/a.cs", 1, 0, "old/a.cs")])
        self.assertEqual(self.forge.changed_files(ref, H1), [("new/a.cs", 1, 0), ("old/a.cs", 0, 0)])

    def test_commit_statuses_are_checks(self):
        self.gh.statuses[H2] = [{"context": "ci/legacy", "state": "pending"},
                                {"context": "ci/old", "state": "error"}]
        got = {c.name: c for c in self.forge.checks(H2)}
        self.assertEqual(got["ci/legacy"].status, "in_progress")
        self.assertTrue(got["ci/old"].failed)

    def test_unreadable_reads_raise(self):
        self.gh.fail("GET", r"/issues\?", status=502)
        with self.assertRaises(ForgeError):
            self.forge.items("af")
        self.gh.fail("GET", r"/check-runs", status=None)
        with self.assertRaises(ForgeError):
            self.forge.checks(H1)

    def test_partial_listing_is_an_error(self):
        full = [{"id": i, "user": {"login": "x"}, "created_at": "2026-01-01T00:00:00Z", "body": ""} for i in range(100)]
        forge = GitHubForge(URL, (URL,), transport=Stub(full))
        with self.assertRaises(ForgeError):
            forge.comments("1")

    def test_malformed_answer_is_an_error(self):
        forge = GitHubForge(URL, (URL,), transport=Stub({"number": 1}))
        with self.assertRaises(ForgeError):
            forge.change("1")
        with self.assertRaises(ForgeError):
            forge.change("../1")
        self.assertEqual(forge.transport.calls, [("GET", "repos/Shyam-Gupta/winforms/pulls/1")])


if __name__ == "__main__":
    unittest.main()
