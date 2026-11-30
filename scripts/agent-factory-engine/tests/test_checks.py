import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from af_engine import checks
from af_engine.checks import CheckSpec, ChecksError

SHA = "c" * 40


def rmtree(path: Path) -> None:
    def onexc(func, p, _):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    shutil.rmtree(path, onexc=onexc)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def py(code: str) -> tuple[str, ...]:
    return (sys.executable, "-c", code)


class TrustedSpecsTests(unittest.TestCase):
    def specs(self, text):
        return checks.trusted_specs(Path("."), SHA, loader=lambda root, sha: text)

    def test_default_when_absent(self):
        self.assertEqual(self.specs(None), [CheckSpec("build", ("cmd", "/c", "build.cmd"), 3600)])
        self.assertEqual(self.specs("schema = 1\n"), list(checks.DEFAULT_SPECS))

    def test_parses_checks(self):
        got = self.specs('[[checks]]\nid = "build"\nrun = ["cmd", "/c", "build.cmd"]\ntimeout = 60\n'
                         '[[checks]]\nid = "unit"\nrun = ["dotnet", "test"]\n')
        self.assertEqual(got, [CheckSpec("build", ("cmd", "/c", "build.cmd"), 60), CheckSpec("unit", ("dotnet", "test"))])

    def test_invalid_is_error(self):
        for text in ("[[checks", 'checks = "x"', "checks = []",
                     '[[checks]]\nid = "a b"\nrun = ["x"]', '[[checks]]\nid = "a"\nrun = []',
                     '[[checks]]\nid = "a"\nrun = ["x"]\ntimeout = 0', '[[checks]]\nid = "a"\nrun = ["x"]\nshell = true',
                     '[[checks]]\nid = "a"\nrun = ["x"]\n[[checks]]\nid = "a"\nrun = ["y"]'):
            with self.assertRaises(ChecksError, msg=text):
                self.specs(text)
        with self.assertRaises(ChecksError):
            checks.trusted_specs(Path("."), "main", loader=lambda r, s: None)

    def test_reads_base_commit_not_head(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "commit", "-q", "--allow-empty", "-m", "no profile")
            bare = git(repo, "rev-parse", "HEAD")
            (repo / ".agent-factory").mkdir()
            (repo / ".agent-factory" / "engine.toml").write_text('[[checks]]\nid = "safe"\nrun = ["echo", "ok"]\n')
            git(repo, "add", ".")
            git(repo, "commit", "-q", "-m", "base")
            base = git(repo, "rev-parse", "HEAD")
            (repo / ".agent-factory" / "engine.toml").write_text('[[checks]]\nid = "safe"\nrun = ["evil"]\n')
            git(repo, "commit", "-q", "-am", "change")
            self.assertEqual(checks.trusted_specs(repo, base), [CheckSpec("safe", ("echo", "ok"))])
            self.assertEqual(checks.trusted_specs(repo, bare), list(checks.DEFAULT_SPECS))
            with self.assertRaises(ChecksError):
                checks.trusted_specs(repo, "d" * 40)


class RunChecksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(rmtree, self.tmp)
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.state = self.tmp / ".factory"
        self.calls = 0

    def runner(self, *a, **kw):
        self.calls += 1
        return subprocess.Popen(*a, **kw)

    def run_checks(self, specs, head=SHA, reader=None):
        return checks.run_checks(self.work, head, specs, self.runner, state_dir=self.state,
                                 head_reader=reader or (lambda p: SHA))

    def test_pass_fail_timeout_and_logs(self):
        res = self.run_checks([
            CheckSpec("ok", py("print('hello')")),
            CheckSpec("bad", py("import sys; sys.exit(4)")),
            CheckSpec("slow", py("import time; time.sleep(60)"), timeout=1),
        ])
        self.assertEqual([(r.id, r.ok, r.exit_code, r.timed_out) for r in res],
                         [("ok", True, 0, False), ("bad", False, 4, False), ("slow", False, None, True)])
        self.assertTrue(all(r.head == SHA for r in res))
        self.assertEqual(res[0].log_path, self.state / "checks" / SHA / "ok.log")
        self.assertIn("hello", res[0].log_path.read_text())
        self.assertLess(res[2].duration, 30)

    def test_results_cached_per_head(self):
        specs = [CheckSpec("ok", py("pass"))]
        first = self.run_checks(specs)
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.run_checks(specs), first)
        self.assertEqual(self.calls, 1)
        self.run_checks([CheckSpec("ok", py("pass"), timeout=5)])
        self.assertEqual(self.calls, 2)
        other = "e" * 40
        self.run_checks(specs, head=other, reader=lambda p: other)
        self.assertEqual(self.calls, 3)

    def test_head_moved_before_and_during(self):
        specs = [CheckSpec("a", py("pass")), CheckSpec("b", py("pass"))]
        res = self.run_checks(specs, reader=lambda p: "f" * 40)
        self.assertEqual([(r.ok, r.reason.startswith("head moved")) for r in res], [(False, True)] * 2)
        self.assertEqual(self.calls, 0)

        heads = iter([SHA, "f" * 40])
        res = self.run_checks(specs, reader=lambda p: next(heads))
        self.assertEqual(self.calls, 1)
        self.assertTrue(all(not r.ok and "head moved" in r.reason for r in res))
        self.assertFalse((self.state / "checks" / SHA / "results.json").exists())

    def test_start_failure_not_cached(self):
        res = self.run_checks([CheckSpec("x", ("af-no-such-program-xyz",))])
        self.assertFalse(res[0].ok)
        self.assertIn("could not start", res[0].reason)

    def test_real_worktree_head(self):
        git(self.work, "init", "-q", "-b", "main")
        git(self.work, "commit", "-q", "--allow-empty", "-m", "x")
        head = git(self.work, "rev-parse", "HEAD")
        res = checks.run_checks(self.work, head, [CheckSpec("ok", py("pass"))], state_dir=self.state)
        self.assertTrue(res[0].ok)
        res = checks.run_checks(self.work, "1" * 40, [CheckSpec("ok", py("pass"))], state_dir=self.state)
        self.assertFalse(res[0].ok)


if __name__ == "__main__":
    unittest.main()
