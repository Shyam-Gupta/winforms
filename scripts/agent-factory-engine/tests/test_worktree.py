import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from af_engine import worktree


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def make_repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "base")
    return repo, git(repo, "rev-parse", "HEAD")


def rmtree(path: Path) -> None:
    def onerror(func, p, _):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    shutil.rmtree(path, onexc=onerror)


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(rmtree, self.tmp)
        self.repo, self.base = make_repo(self.tmp)
        self.work = self.tmp / "wt"

    def test_create_is_idempotent_and_recovers_branch(self):
        p = worktree.create(self.repo, "job-1", self.base, "factory/1", self.work)
        self.assertEqual(p, self.work / "job-1")
        self.assertEqual(worktree.head(p), self.base)
        self.assertEqual(worktree.create(self.repo, "job-1", self.base, "factory/1", self.work), p)

        (p / "b.txt").write_text("b\n", encoding="utf-8")
        git(p, "add", "b.txt")
        git(p, "commit", "-q", "-m", "work")
        commits = worktree.commits_since(p, self.base)
        self.assertEqual(commits, [worktree.head(p)])

        worktree.remove(p)
        self.assertFalse(p.exists())
        again = worktree.create(self.repo, "job-1", self.base, "factory/1", self.work)
        self.assertEqual(worktree.commits_since(again, self.base), commits)
        worktree.remove(again, repo_root=self.repo)

    def test_path_on_other_branch_is_error(self):
        worktree.create(self.repo, "job-1", self.base, "factory/1", self.work)
        with self.assertRaisesRegex(worktree.WorktreeError, "not factory/2"):
            worktree.create(self.repo, "job-1", self.base, "factory/2", self.work)

    def test_rejects_option_like_refs_and_bad_ids(self):
        for args in (("job-1", "--upload-pack=x", "b"), ("job-1", self.base, "-b"), ("../x", self.base, "b")):
            with self.assertRaises(worktree.WorktreeError):
                worktree.create(self.repo, *args, work_root=self.work)

    def test_readonly_checkout_is_exact_detached_head(self):
        author = worktree.create(self.repo, "job-1", self.base, "factory/1", self.work)
        (author / "b.txt").write_text("b\n", encoding="utf-8")
        git(author, "add", "b.txt")
        git(author, "commit", "-q", "-m", "work")
        sha = worktree.head(author)
        (author / "b.txt").write_text("uncommitted\n", encoding="utf-8")

        r = worktree.checkout_readonly(self.repo, sha, self.work)
        self.assertNotEqual(r, author)
        self.assertEqual(worktree.head(r), sha)
        self.assertEqual((r / "b.txt").read_text(encoding="utf-8"), "b\n")
        self.assertFalse(os.access(r / "b.txt", os.W_OK))
        entry = next(e for e in worktree.list_worktrees(self.repo) if Path(e["worktree"]).name == r.name)
        self.assertIn("detached", entry)
        self.assertEqual(worktree.checkout_readonly(self.repo, sha, self.work), r)

        worktree.remove(r)
        self.assertFalse(r.exists())
        with self.assertRaises(worktree.WorktreeError):
            worktree.checkout_readonly(self.repo, "main", self.work)

    def test_default_work_root_is_git_ignored_state_dir(self):
        self.assertEqual(worktree.default_work_root(Path("x")), Path("x") / ".factory" / "worktrees")


if __name__ == "__main__":
    unittest.main()
