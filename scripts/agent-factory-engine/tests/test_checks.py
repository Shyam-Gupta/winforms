import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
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
        trx = self.state / "checks" / SHA / "tests-wf-trx"
        self.assertEqual(argv, [dotnet, "test", "--project",
                                os.path.join("src", "test", "unit", "System.Windows.Forms", "WF.Tests.csproj"),
                                "--no-build", "--", "--results-directory", str(trx), "--report-trx",
                                "--report-trx-filename", "wf-0.trx"])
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
        self.assertEqual(r.reason, "failed: D.Tests.vbproj (exit code 2: no failed tests identified); "
                                   "passed: WF.Tests.csproj")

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


TRX_SAMPLE = """<?xml version="1.0" encoding="utf-8"?>
<TestRun id="2600daf2-17e0-4f40-9f74-e1006739f792" name="t" xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">
  <Results>
    <UnitTestResult executionId="3f99" testId="81d9" testName="System.Windows.Forms.Tests.StatusStripTests.StatusStrip_RendersBorderCorrectly" duration="00:00:00.0230000" outcome="Failed" testListId="8c84">
      <Output>
        <ErrorInfo>
          <Message>Polyline16Validator did not receive expected records

[ENHMETAHEADER] Bounds: {X=0,Y=0,Width=283,Height=21}</Message>
          <StackTrace>   at System.Windows.Forms.Tests.StatusStripTests.StatusStrip_RendersBorderCorrectly()</StackTrace>
        </ErrorInfo>
      </Output>
    </UnitTestResult>
    <UnitTestResult executionId="a7e5" testId="bbc4" testName="System.Windows.Forms.Tests.ListViewItem_IKeyboardToolTipTests.ListViewItemKeyboardToolTip_InvokeIsHoveredWithMouse_ReturnsExpected(isHovered: True)" outcome="Failed" testListId="8c84">
      <Output><ErrorInfo><Message>Assert.True() Failure</Message></ErrorInfo></Output>
    </UnitTestResult>
    <UnitTestResult executionId="b1" testId="c1" testName="System.Windows.Forms.Tests.ScreenTests.Screen_FromHandle_ZeroHandle_ReturnsExpected" outcome="Passed" testListId="8c84" />
    <UnitTestResult executionId="b2" testId="c2" testName="System.Windows.Forms.Tests.ScreenDcCacheTests.StressTest" outcome="NotExecuted" testListId="8c84" />
  </Results>
</TestRun>
"""

LOG_SAMPLE = """# targeted tests winforms at abc: [...]
failed System.Windows.Forms.Tests.StatusStripTests.StatusStrip_RendersBorderCorrectly (23ms)
  from Q:\\w\\artifacts\\bin\\System.Windows.Forms.Tests.dll (net12.0|x64)
  Polyline16Validator did not receive expected records
  
    at System.Windows.Forms.Metafiles.EmfValidator.Validate()
failed System.Windows.Forms.Tests.ListViewItem_IKeyboardToolTipTests.Hovered(isHovered: True) (6m 29s 363ms)
  from Q:\\w\\artifacts\\bin\\System.Windows.Forms.Tests.dll (net12.0|x64)
  Assert.True() Failure
failed System.Windows.Forms.Tests.StatusStripTests.StatusStrip_RendersBorderCorrectly (23ms)
skipped System.Windows.Forms.Tests.ScreenDcCacheTests.StressTest
  Run manually.
Q:\\w\\artifacts\\bin\\System.Windows.Forms.Tests.dll (net12.0|x64) failed with 3 error(s) [+89590/x3/?903] (6m 29s 363ms)
Exit code: 2

Test run summary: Failed!
  total: 90510
  failed: 3
  succeeded: 89590
  skipped: 903
  duration: 6m 30s 456ms
Test run completed with non-success exit code: 2. At least one test failed.
"""


class ParseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(rmtree, self.tmp)

    def test_trx(self):
        self.assertIsNone(checks.parse_trx(self.tmp))
        (self.tmp / "a.trx").write_text(TRX_SAMPLE, encoding="utf-8")
        run = checks.parse_trx(self.tmp)
        self.assertEqual(run.source, "trx")
        self.assertEqual(run.failed, {
            "System.Windows.Forms.Tests.StatusStripTests.StatusStrip_RendersBorderCorrectly":
                "Polyline16Validator did not receive expected records",
            "System.Windows.Forms.Tests.ListViewItem_IKeyboardToolTipTests."
            "ListViewItemKeyboardToolTip_InvokeIsHoveredWithMouse_ReturnsExpected(isHovered: True)":
                "Assert.True() Failure"})
        self.assertEqual(run.passed, {"System.Windows.Forms.Tests.ScreenTests.Screen_FromHandle_ZeroHandle_ReturnsExpected"})
        self.assertEqual(run.occurrences, 2)
        (self.tmp / "b.trx").write_text("<TestRun", encoding="utf-8")
        self.assertIsNone(checks.parse_trx(self.tmp))

    def test_log_fallback(self):
        log = self.tmp / "t.log"
        log.write_text(LOG_SAMPLE, encoding="utf-8")
        run = checks.parse_log(log)
        self.assertEqual(run.failed, {
            "System.Windows.Forms.Tests.StatusStripTests.StatusStrip_RendersBorderCorrectly":
                "Polyline16Validator did not receive expected records",
            "System.Windows.Forms.Tests.ListViewItem_IKeyboardToolTipTests.Hovered(isHovered: True)":
                "Assert.True() Failure"})
        self.assertEqual((run.occurrences, run.summary, run.source), (3, 3, "log"))

    def test_filter_method(self):
        self.assertEqual(checks.filter_method("N.C.M(isHovered: True, s: \"a(b\")"), "N.C.M")
        self.assertEqual(checks.filter_method("N.C.M<Int32>(x: 1)"), "N.C.M")
        self.assertEqual(checks.filter_method("N.C.M"), "N.C.M")


BASE = "b" * 40
MERGE_BASE = "a" * 40
BUILD = CheckSpec("build", ("cmd", "/c", "build.cmd"), 600)


class TriageTests(unittest.TestCase):
    """Retry and baseline triage, with a scripted fake `dotnet test` and git."""

    WF = "src/System.Windows.Forms/A.cs"
    PROJECT = "src/test/unit/System.Windows.Forms/WF.Tests.csproj"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(rmtree, self.tmp)
        self.work = self.tmp / "work"
        self.state = self.tmp / ".factory"
        self.spec = checks.trusted_tests(Path("."), SHA, loader=lambda r, s: TESTS_TOML)
        (self.work / self.PROJECT).parent.mkdir(parents=True)
        (self.work / self.PROJECT).write_text("<Project />", encoding="utf-8")
        (self.work / ".dotnet").mkdir()
        (self.work / ".dotnet" / "dotnet.exe").write_bytes(b"")
        self.head_fail = {"N.T.A", "N.T.B(x: 1)", "N.T.C"}
        self.retry_fail = {"N.T.B(x: 1)", "N.T.C"}  # still failing on retry: N.T.A is flaky
        self.base_fail = {"N.T.B(x: 1)"}  # N.T.C is new
        self.trx = True
        self.build_code = 0
        self.head_code = None  # overrides the head run's exit code
        self.calls = []
        self.worktrees = {}

    def git(self, args, cwd):
        self.calls.append(("git", list(args)))
        if args[0] == "merge-base":
            return MERGE_BASE + "\n"
        if args[:2] == ["worktree", "list"]:
            return "".join(f"worktree {p}\nHEAD {sha}\ndetached\n\n" for p, sha in self.worktrees.items())
        if args[:2] == ["worktree", "add"]:
            path, sha = Path(args[3]), args[4]
            (path / self.PROJECT).parent.mkdir(parents=True)
            (path / self.PROJECT).write_text("<Project />", encoding="utf-8")
            self.worktrees[str(path)] = sha
            return ""
        if args == ["rev-parse", "HEAD"]:
            return self.worktrees.get(str(cwd), SHA) + "\n"
        return ""

    def runner(self, argv, **kw):
        cwd = Path(kw["cwd"])
        at_base = cwd != self.work
        if argv[0] == "cmd":
            self.calls.append(("build", str(cwd)))
            (cwd / ".dotnet").mkdir(exist_ok=True)
            (cwd / ".dotnet" / "dotnet.exe").write_bytes(b"")
            return session._FakeProc(self.build_code, False)
        methods = [argv[i + 1] for i, a in enumerate(argv) if a == "--filter-method"]
        phase = "base" if at_base else ("retry" if methods else "head")
        self.calls.append((phase, methods))
        if phase == "head":
            names, failing = sorted(self.head_fail), self.head_fail
        else:
            names = sorted(n for n in self.head_fail | {"N.T.B(x: 2)"} if checks.filter_method(n) in methods)
            failing = self.base_fail if at_base else self.retry_fail
        failed = [n for n in names if n in failing]
        out = kw["stdout"]
        for n in failed:
            out.write(f"failed {n} (3ms)\n  from X.dll (net12.0|x64)\n  boom {n}\n".encode())
        out.write(f"\nTest run summary: {'Failed!' if failed else 'Passed!'}\n  total: {len(names)}\n"
                  f"  failed: {len(failed)}\n".encode())
        if self.trx:
            d = Path(argv[argv.index("--results-directory") + 1])
            rows = "".join(f'<UnitTestResult testName="{n}" outcome="{"Failed" if n in failed else "Passed"}">'
                           f"<Output><ErrorInfo><Message>boom {n}</Message></ErrorInfo></Output></UnitTestResult>"
                           for n in names)
            (d / argv[argv.index("--report-trx-filename") + 1]).write_text(
                f'<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010"><Results>{rows}'
                f"</Results></TestRun>", encoding="utf-8")
        code = 2 if failed else 0
        if phase == "head" and self.head_code is not None:
            code = self.head_code
        return session._FakeProc(code, False)

    def run_tests(self, head=SHA, spec=None, build=BUILD):
        ticks = iter(range(0, 10**6, 100))
        return checks.run_tests(self.work, head, spec or self.spec, [self.WF], ok_build(head), self.runner,
                                lambda: next(ticks), state_dir=self.state, sleep=lambda s: None,
                                head_reader=lambda p: head, env_source={"Path": r"C:\Windows", "GH_TOKEN": "x"},
                                base=BASE, repo_root=self.tmp, build=build, git=self.git)

    def phases(self):
        return [c[0] for c in self.calls if c[0] != "git"]

    def test_all_flaky_passes_without_baseline(self):
        self.retry_fail = set()
        r = self.run_tests()
        self.assertTrue(r.ok, r.reason)
        self.assertEqual(r.reason, "passed: WF.Tests.csproj (3 flaky)")
        self.assertEqual(self.phases(), ["head", "retry"])
        self.assertEqual(self.calls[1][1], ["N.T.A", "N.T.B", "N.T.C"])
        self.assertIn("flaky, passed on retry (3):\n    N.T.A\n", r.details)
        self.assertEqual(r.repair_details, "")

    def test_pre_existing_failures_pass_and_baseline_is_cached(self):
        self.base_fail = {"N.T.B(x: 1)", "N.T.C"}
        r = self.run_tests()
        self.assertTrue(r.ok, r.reason)
        self.assertEqual(r.reason, f"passed: WF.Tests.csproj (1 flaky, 2 pre-existing at base {MERGE_BASE[:12]})")
        self.assertEqual(self.phases(), ["head", "retry", "build", "base"])
        self.assertEqual([c for c in self.calls if c[0] == "base"], [("base", ["N.T.B", "N.T.C"])])
        self.assertIn(["merge-base", BASE, SHA], [c[1] for c in self.calls if c[0] == "git"])
        add = next(c[1] for c in self.calls if c[0] == "git" and c[1][:2] == ["worktree", "add"])
        self.assertEqual(add, ["worktree", "add", "--detach", str(self.state / "baseline" / MERGE_BASE), MERGE_BASE])
        self.assertIn(f"pre-existing, also failing at base {MERGE_BASE[:12]} (2):", r.details)
        self.assertTrue((self.state / "checks" / SHA / "tests-wf-baseline.log").is_file())
        # Another head on the same base reuses the baseline worktree, build and run.
        other = "d" * 40
        self.calls.clear()
        r2 = self.run_tests(head=other)
        self.assertTrue(r2.ok, r2.reason)
        self.assertEqual(self.phases(), ["head", "retry"])

    def test_new_failure_fails_with_only_new_name(self):
        r = self.run_tests()
        self.assertFalse(r.ok)
        self.assertEqual(r.reason, f"failed: WF.Tests.csproj (1 new failure; 1 flaky, 1 pre-existing at base "
                                   f"{MERGE_BASE[:12]})")
        self.assertIn("new failures (1):\n    N.T.C", r.details)
        self.assertEqual(r.repair_details, "[WF.Tests.csproj] failed N.T.C: boom N.T.C")
        # Cached with the head: no rerun.
        n = len(self.calls)
        self.assertEqual(self.run_tests().reason, r.reason)
        self.assertEqual(len(self.calls), n)

    def test_log_fallback_triage(self):
        self.trx = False
        self.retry_fail = set()
        self.assertTrue(self.run_tests().ok)
        self.calls.clear()
        self.retry_fail = {"N.T.C"}
        self.base_fail = set()
        r = self.run_tests(head="d" * 40)
        self.assertFalse(r.ok)  # without a TRX a retry with any failure counts nothing as flaky
        self.assertEqual(r.reason, "failed: WF.Tests.csproj (3 new failures)")

    def test_unidentified_failures_fail(self):
        self.head_code = 1
        r = self.run_tests()
        self.assertEqual(r.reason, "failed: WF.Tests.csproj (exit code 1)")
        self.assertEqual(self.phases(), ["head"])
        self.head_code, self.trx, self.head_fail = 2, False, set()
        r = self.run_tests(head="d" * 40)
        self.assertEqual(r.reason, "failed: WF.Tests.csproj (exit code 2: no failed tests identified)")
        self.assertIn("exit code 2", r.repair_details)

    def test_baseline_build_failure_fails(self):
        self.build_code = 1
        r = self.run_tests()
        self.assertFalse(r.ok)
        self.assertIn("2 failed tests, baseline indeterminate: build at base", r.reason)
        self.assertEqual(self.phases(), ["head", "retry", "build"])
        self.assertIn("N.T.B(x: 1)", r.repair_details)
        r = self.run_tests(head="d" * 40, build=None)
        self.assertIn("baseline indeterminate: no trusted build check", r.reason)

    def test_too_many_failures_are_not_triaged(self):
        r = self.run_tests(spec=replace(self.spec, max_retry=2))
        self.assertFalse(r.ok)
        self.assertEqual(r.reason, "failed: WF.Tests.csproj (3 failed tests, 3 failed tests exceed max_retry 2, "
                                   "not triaged)")
        self.assertEqual(self.phases(), ["head"])

    def test_policy_disables_triage(self):
        r = self.run_tests(spec=replace(self.spec, retry_failures=False, baseline=False))
        self.assertFalse(r.ok)
        self.assertIn("3 failed tests, baseline disabled", r.reason)
        self.assertEqual(self.phases(), ["head"])


if __name__ == "__main__":
    unittest.main()
