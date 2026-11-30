import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from af_engine import checks, session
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


TESTS_TOML = '''
[[checks]]
id = "build"
run = ["cmd", "/c", "build.cmd"]
[tests]
require_for = ["src/**/*.cs"]
exempt = ["src/test/integration/**"]
[[test_targets]]
id = "wf"
paths = ["src/System.Windows.Forms/**", "src/test/unit/System.Windows.Forms/**"]
project = "src/test/unit/System.Windows.Forms/WF.Tests.csproj"
timeout = 60
[[test_targets]]
id = "drawing"
paths = ["src/System.Drawing.Common/**"]
project = "src/System.Drawing.Common/tests/D.Tests.vbproj"
'''


def ok_build(head=SHA, ok=True):
    return [checks.CheckResult("build", ok, head, 0 if ok else 1, 1.0, None)]


class TrustedTestsTests(unittest.TestCase):
    def load(self, text):
        return checks.trusted_tests(Path("."), SHA, loader=lambda root, sha: text)

    def test_parses_and_absent(self):
        self.assertIsNone(self.load(None))
        self.assertIsNone(self.load('[[checks]]\nid = "b"\nrun = ["x"]\n'))
        spec = self.load(TESTS_TOML)
        self.assertEqual([(t.id, t.timeout) for t in spec.targets], [("wf", 60), ("drawing", 3600)])
        self.assertEqual(spec.require_for, ("src/**/*.cs",))

    def test_invalid_is_error(self):
        for text in (TESTS_TOML.replace("WF.Tests.csproj", "../WF.csproj"),
                     TESTS_TOML.replace("timeout = 60", "timeout = 60\nshell = true"),
                     TESTS_TOML.replace('id = "build"', 'id = "tests"'),
                     TESTS_TOML + "[tests.extra]\n"):
            with self.assertRaises(ChecksError, msg=text):
                self.load(text)

    def test_selection(self):
        spec = self.load(TESTS_TOML)
        sel = lambda files: tuple((t.id for t in spec.select(files)[0]))  # noqa: E731
        self.assertEqual(sel(["docs/a.md", "README.md"]), ())
        self.assertEqual(sel(["src/System.Windows.Forms/System/A.cs"]), ("wf",))
        self.assertEqual(sel(["SRC\\System.Drawing.Common\\b.cs", "src/test/unit/System.Windows.Forms/T.cs"]),
                         ("wf", "drawing"))
        self.assertEqual(spec.select(["src/Other/x.cs", "src/Other/x.md", "src/test/integration/y.cs"]),
                         ([], ["src/Other/x.cs"]))


class RunTestsTests(unittest.TestCase):
    WF = "src/System.Windows.Forms/A.cs"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(rmtree, self.tmp)
        self.work = self.tmp / "work"
        self.state = self.tmp / ".factory"
        self.spec = checks.trusted_tests(Path("."), SHA, loader=lambda r, s: TESTS_TOML)
        for t in self.spec.targets:
            (self.work / t.project).parent.mkdir(parents=True, exist_ok=True)
            (self.work / t.project).write_text("<Project />", encoding="utf-8")
        (self.work / ".dotnet").mkdir()
        (self.work / ".dotnet" / "dotnet.exe").write_bytes(b"")
        self.calls = []
        self.codes = {}

    def runner(self, argv, **kw):
        self.calls.append((argv, kw))
        project = argv[argv.index("--project") + 1]
        code = self.codes.get(project.replace(os.sep, "/"), 0)
        kw["stdout"].write(b"  Failed WF.Tests.SomeTest [12 ms]\n  Assert.Equal() Failure\nother\n" if code else b"ok\n")
        if code == "raise":
            raise OSError("cannot start")
        return session._FakeProc(None if code == "hang" else code, code == "hang")

    def run_tests(self, files, prior=None, head=SHA, reader=None, clock=None):
        ticks = iter(range(0, 10**6, 100))
        return checks.run_tests(self.work, head, self.spec, files, ok_build(head) if prior is None else prior,
                                self.runner, clock or (lambda: next(ticks)), state_dir=self.state,
                                sleep=lambda s: None, head_reader=reader or (lambda p: SHA),
                                env_source={"Path": r"C:\Windows", "GH_TOKEN": "secret", "DOTNET_ROOT": r"C:\x"})

    def test_docs_only_passes_without_running(self):
        r = self.run_tests(["docs/factory/engine.md"])
        self.assertEqual((r.id, r.ok, r.reason), ("tests", True, "no targeted tests selected"))
        self.assertEqual(self.calls, [])

    def test_require_for_without_target_fails(self):
        r = self.run_tests(["src/Other/B.cs", "src/Other/A.cs", self.WF])
        self.assertFalse(r.ok)
        self.assertEqual(r.reason, "no test target for src/Other/A.cs, src/Other/B.cs")
        self.assertEqual(self.calls, [])

    def test_runs_selected_projects_with_repo_sdk(self):
        r = self.run_tests([self.WF, "src/System.Drawing.Common/x.cs"])
        self.assertTrue(r.ok)
        self.assertEqual(r.reason, "passed: WF.Tests.csproj, D.Tests.vbproj")
        dotnet = str(self.work / ".dotnet" / "dotnet.exe")
        argv, kw = self.calls[0]
        self.assertEqual(argv, [dotnet, "test", "--project",
                                os.path.join("src", "test", "unit", "System.Windows.Forms", "WF.Tests.csproj"),
                                "--no-build"])
        self.assertEqual(kw["cwd"], str(self.work))
        env = kw["env"]
        self.assertEqual(env["DOTNET_ROOT"], str(self.work / ".dotnet"))
        self.assertEqual(env["PATH"], str(self.work / ".dotnet") + os.pathsep + r"C:\Windows")
        self.assertNotIn("Path", env)
        self.assertNotIn("GH_TOKEN", env)
        self.assertEqual(env["DOTNET_MULTILEVEL_LOOKUP"], "0")
        self.assertTrue((self.state / "checks" / SHA / "tests-wf.log").is_file())
        self.assertTrue((self.state / "checks" / SHA / "tests-drawing.log").is_file())

    def test_failure_lists_projects_and_details(self):
        self.codes = {"src/test/unit/System.Windows.Forms/WF.Tests.csproj": 1, "src/System.Drawing.Common/tests/D.Tests.vbproj": "hang"}
        r = self.run_tests([self.WF, "src/System.Drawing.Common/x.cs"])
        self.assertFalse(r.ok)
        self.assertEqual(r.reason, "failed: WF.Tests.csproj (exit code 1), D.Tests.vbproj (timed out after 3600s)")
        self.assertIn("[WF.Tests.csproj]   Failed WF.Tests.SomeTest", r.details)
        self.assertIn("Assert.Equal() Failure", r.details)
        self.assertNotIn("other", r.details)
        self.assertLessEqual(len(r.details), checks.DETAIL_CHARS)

    def test_partial_failure_names_passing_projects(self):
        self.codes = {"src/System.Drawing.Common/tests/D.Tests.vbproj": 2}
        r = self.run_tests([self.WF, "src/System.Drawing.Common/x.cs"])
        self.assertEqual(r.reason, "failed: D.Tests.vbproj (exit code 2); passed: WF.Tests.csproj")

    def test_blocked_when_build_did_not_pass(self):
        r = self.run_tests([self.WF], prior=ok_build(ok=False))
        self.assertEqual((r.ok, r.blocked, r.reason), (False, True, "not run: build did not pass"))
        self.assertEqual(self.calls, [])
        self.assertTrue(self.run_tests([self.WF]).ok)

    def test_missing_project_and_sdk(self):
        (self.work / self.spec.targets[0].project).unlink()
        r = self.run_tests([self.WF])
        self.assertFalse(r.ok)
        self.assertIn("test project missing at head: src/test/unit/System.Windows.Forms/WF.Tests.csproj (wf)", r.reason)
        (self.work / ".dotnet" / "dotnet.exe").unlink()
        r = self.run_tests(["src/System.Drawing.Common/x.cs"])
        self.assertIn(".dotnet/dotnet.exe not found", r.reason)
        self.assertEqual(self.calls, [])

    def test_project_path_revalidated(self):
        bad = checks.TestTarget("evil", ("src/**",), "../outside/E.csproj")
        self.spec = checks.TestsSpec((bad,))
        r = self.run_tests(["src/a.cs"])
        self.assertFalse(r.ok)
        self.assertIn("evil", r.reason)
        self.assertEqual(self.calls, [])

    def test_cache_keyed_by_head_and_project_set(self):
        self.assertTrue(self.run_tests([self.WF]).ok)
        self.codes = {"src/test/unit/System.Windows.Forms/WF.Tests.csproj": 1}
        self.assertTrue(self.run_tests([self.WF]).ok)
        self.assertEqual(len(self.calls), 1)
        r = self.run_tests([self.WF, "src/System.Drawing.Common/x.cs"])
        self.assertFalse(r.ok)
        self.assertEqual(len(self.calls), 3)
        r2 = self.run_tests([self.WF, "src/System.Drawing.Common/x.cs"])
        self.assertEqual((r2.reason, r2.details), (r.reason, r.details))
        self.assertEqual(len(self.calls), 3)
        other = "d" * 40
        self.run_tests([self.WF], head=other, reader=lambda p: other)
        self.assertEqual(len(self.calls), 4)

    def test_unstartable_is_not_cached(self):
        self.codes = {"src/test/unit/System.Windows.Forms/WF.Tests.csproj": "raise"}
        r = self.run_tests([self.WF])
        self.assertIn("could not start", r.reason)
        self.codes = {}
        self.assertTrue(self.run_tests([self.WF]).ok)

    def test_head_moved(self):
        r = self.run_tests([self.WF], reader=lambda p: "e" * 40)
        self.assertFalse(r.ok)
        self.assertIn("head moved", r.reason)
        self.assertEqual(self.calls, [])
        heads = iter([SHA, "e" * 40])
        r = self.run_tests([self.WF], reader=lambda p: next(heads))
        self.assertIn("head moved", r.reason)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.run_tests([self.WF]).ok)
        self.assertEqual(len(self.calls), 2)
        with self.assertRaises(ChecksError):
            self.run_tests([self.WF], head="main")

    def test_changed_files(self):
        seen = []

        def fake_git(args, cwd):
            seen.append(args)
            return "a.cs\0dir/b c.vb\0"
        self.assertEqual(checks.changed_files(self.work, "A" * 40, SHA, fake_git), ["a.cs", "dir/b c.vb"])
        self.assertIn(f"{'a' * 40}...{SHA}", seen[0])
        with self.assertRaises(ChecksError):
            checks.changed_files(self.work, "main", SHA, fake_git)


if __name__ == "__main__":
    unittest.main()
