"""Read-only checks against the real fork. Skipped unless AF_LIVE=1; never writes, never touches upstream."""

import os
import unittest

from af_engine.forge import ForgeError
from af_engine.github import GitHubForge

FORK = "https://github.com/Shyam-Gupta/winforms"


@unittest.skipUnless(os.environ.get("AF_LIVE") == "1", "set AF_LIVE=1 to run read-only checks against the fork")
class LiveFork(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.forge = GitHubForge(FORK, (FORK,))
        real = cls.forge.transport.rest

        def read_only(method, path, body=None):
            if method != "GET":
                raise AssertionError(f"live test attempted a write: {method} {path}")
            return real(method, path, body)

        cls.forge.transport.rest = read_only
        cls.forge.transport.graphql = lambda *a: (_ for _ in ()).throw(AssertionError("live test attempted graphql"))

    def test_identity(self):
        self.assertTrue(self.forge.identity())

    def test_items(self):
        items = self.forge.items("factory-ready", state="all")
        self.assertEqual(items, sorted(items, key=lambda i: (i.created, int(i.ref))))

    def test_change_read(self):
        pulls = self.forge.transport.rest("GET", "repos/Shyam-Gupta/winforms/pulls?state=all&per_page=1")
        if not pulls:
            self.skipTest("the fork has no pull requests")
        ch = self.forge.change(str(pulls[0]["number"]))
        self.assertIn(ch.state, ("open", "closed", "merged"))
        self.assertRegex(ch.head, r"^[0-9a-f]{40}$")
        found = self.forge.find_change(ch.branch)  # None when the head lives in another fork
        self.assertTrue(found is None or found.branch == ch.branch)

    def test_missing_item_raises(self):
        with self.assertRaises(ForgeError):
            self.forge.item("999999999")


if __name__ == "__main__":
    unittest.main()
