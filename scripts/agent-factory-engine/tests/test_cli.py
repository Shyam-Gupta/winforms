import io
import shutil
import tempfile
import unittest
from pathlib import Path

from af_engine import config as cfg
from af_engine import loop, session
from af_engine.cli import EXIT_FAIL, EXIT_OK, EXIT_USAGE, main
from af_engine.doctor import Host
from af_engine.forge import FakeForge
from af_engine.lease import Lease
from af_engine.state import Job, StateStore

from test_lock import copy_locked_tree

REPO = Path(__file__).resolve().parents[3]


def fake_host(missing=(), gh_auth_code=0, python=(3, 12, 0), help_flags=session.REQUIRED_FLAGS,
              remote_url="https://github.com/Shyam-Gupta/winforms.git"):
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[:3] == ["gh", "auth", "status"]:
            return gh_auth_code, "You are not logged into any GitHub hosts." if gh_auth_code else "Logged in"
        if argv[:2] == ["copilot", "--help"]:
            return 0, "Options:\n" + "".join(f"  {f} <value>\n" for f in help_flags)
        if argv[:1] == ["git"] and "get-url" in argv:
            return (0, remote_url + "\n") if remote_url else (2, "error: No such remote 'fork'")
        return 0, ""

    host = Host(run=run, which=lambda name: None if name in missing else f"C:\\bin\\{name}.exe", python=python)
    return host, calls


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        copy_locked_tree(self.root)
        shutil.copyfile(REPO / cfg.CONFIG_PATH, self.root / cfg.CONFIG_PATH)
        self.store = StateStore(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def cli(self, *argv, host=None, forge=None, sleep=None):
        out = io.StringIO()
        forge = forge or FakeForge()
        code = main(["--root", str(self.root), *argv], host=host or fake_host()[0], out=out,
                    deps_factory=lambda c: loop.Deps(forge=forge), sleep=sleep or (lambda s: None))
        return code, out.getvalue()

    def test_doctor_all_green(self):
        host, calls = fake_host()
        code, out = self.cli("doctor", host=host)
        self.assertEqual(code, EXIT_OK, out)
        self.assertNotIn("FAIL", out)
        self.assertIn(["gh", "auth", "status", "--hostname", "github.com"], calls)

    def test_doctor_reports_each_failure_with_remedy(self):
        host, _ = fake_host(missing=("copilot",), gh_auth_code=1, python=(3, 10, 4))
        target = self.root / "scripts" / "agent-factory" / "agent_factory" / "roles.py"
        target.write_bytes(target.read_bytes() + b"#")
        text = (self.root / cfg.CONFIG_PATH).read_text(encoding="utf-8")
        (self.root / cfg.CONFIG_PATH).write_text(
            text.replace('url = "https://github.com/Shyam-Gupta/winforms"', 'url = "https://github.com/dotnet/winforms"'),
            encoding="utf-8",
        )
        code, out = self.cli("doctor", host=host)
        self.assertEqual(code, EXIT_FAIL)
        for name in ("python >= 3.11", "copilot on PATH", "copilot supports required flags", "gh authenticated",
                     "harness lock", "forge url", "fork remote matches"):
            self.assertIn(f"[FAIL] {name}", out)
        self.assertIn("gh auth login", out)
        self.assertIn("[ok] engine config valid", out)
        self.assertIn("doctor: 4 ok, 7 failed", out)

    def test_doctor_missing_copilot_flags_and_remote(self):
        host, _ = fake_host(help_flags=session.REQUIRED_FLAGS[1:], remote_url=None)
        code, out = self.cli("doctor", host=host)
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn(f"[FAIL] copilot supports required flags: missing {session.REQUIRED_FLAGS[0]}", out)
        self.assertIn("[FAIL] fork remote matches forge url: git remote 'fork' not found", out)
        host, _ = fake_host(remote_url="https://github.com/dotnet/winforms.git")
        out = self.cli("doctor", host=host)[1]
        self.assertIn("[FAIL] fork remote matches forge url: remote 'fork' fetch URL https://github.com/dotnet", out)

    def test_doctor_invalid_config(self):
        (self.root / cfg.CONFIG_PATH).write_text("schema = 1\nbogus = 1\n", encoding="utf-8")
        code, out = self.cli("doctor")
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("[FAIL] engine config valid", out)
        self.assertIn("unknown key", out)

    def test_status_stop_resume(self):
        self.assertEqual(self.cli("status"), (EXIT_OK, "no jobs\n"))
        self.store.create("issue-1", "1")
        code, out = self.cli("stop", "issue-1")
        self.assertEqual(code, EXIT_OK)
        parked = self.store.load("issue-1").parked
        self.assertEqual((parked.kind, parked.reason), ("human", "stopped by operator"))
        code, out = self.cli("status")
        self.assertIn("issue-1  item #1  stage claim", out)
        self.assertIn("PARKED (human)", out)
        self.assertEqual(self.cli("resume", "issue-1")[0], EXIT_OK)
        self.assertIsNone(self.store.load("issue-1").parked)
        self.assertIn("not parked", self.cli("resume", "issue-1")[1])
        self.assertEqual(self.cli("stop", "nope")[0], EXIT_FAIL)

    def recheck_job(self, stage="repair", head="a" * 40):
        job = self.store.create("issue-1", "1", stage)
        job.head, job.change, job.repair_round = head, 7, 2
        job.extra.update(checks=[{"id": "build", "ok": False, "head": head}], decision={"action": "repair"})
        self.store.save(job)
        cache = self.store.dir / "checks" / head / "results.json"
        cache.parent.mkdir(parents=True)
        cache.write_text("{}", encoding="utf-8")
        (cache.parent / "build.log").write_text("log", encoding="utf-8")
        return job, cache

    def test_recheck_discards_results_and_returns_to_test(self):
        job, cache = self.recheck_job()
        self.store.park(job, "author reported done but committed nothing new", "human")
        code, out = self.cli("recheck", "issue-1")
        self.assertEqual(code, EXIT_OK, out)
        self.assertFalse(cache.exists())
        self.assertTrue((cache.parent / "build.log").exists())
        job = self.store.load("issue-1")
        self.assertEqual((job.stage, job.parked, job.repair_round), ("test", None, 2))
        self.assertNotIn("checks", job.extra)
        self.assertNotIn("decision", job.extra)
        log = self.store.log_path.read_text(encoding="utf-8")
        self.assertIn('"event": "job.recheck"', log)
        self.assertIn("recheck by operator", log)

    def test_recheck_reset_repairs(self):
        self.recheck_job()
        code, out = self.cli("recheck", "issue-1", "--reset-repairs")
        self.assertEqual(code, EXIT_OK, out)
        self.assertIn("repair round 2 -> 0", out)
        self.assertEqual(self.store.load("issue-1").repair_round, 0)

    def test_recheck_refusals(self):
        self.assertEqual(self.cli("recheck", "nope")[0], EXIT_FAIL)
        job, cache = self.recheck_job()
        self.store.begin_intent(job, "publish", {"next": "test"})
        code, out = self.cli("recheck", "issue-1")
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("pending publish intent", out)
        self.assertTrue(cache.exists())
        self.assertEqual(self.store.load("issue-1").stage, "repair")
        for stage in ("done", "close", "fix"):
            self.store.save(Job(
                id="issue-1", item="1", stage=stage, created="t", updated="t", head="b" * 40, change=7))
            code, out = self.cli("recheck", "issue-1")
            self.assertEqual(code, EXIT_FAIL, stage)
            self.assertIn(f"stage {stage}", out)
        self.store.save(Job(id="issue-1", item="1", stage="gate", created="t",
                                                             updated="t"))
        code, out = self.cli("recheck", "issue-1")
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("no published head", out)

    def test_status_shows_unreadable(self):
        self.store.ensure()
        (self.store.jobs_dir / "bad.json").write_text("{", encoding="utf-8")
        code, out = self.cli("status")
        self.assertIn("bad  UNREADABLE", out)
        self.assertIn("blocks new work", out)

    def test_cycle_recovers_with_forge_then_fails_closed_without_base(self):
        forge = FakeForge()
        ref = forge.add_item("x", labels=("factory-ready",))
        forge.claim(ref, forge.login, "op")
        job = self.store.create(f"issue-{ref}", ref)
        self.store.begin_intent(job, "claim", {"item": ref, "next": "fix"})
        code, out = self.cli("cycle", forge=forge)
        self.assertIn("recovery: 1 done", out)
        self.assertEqual(self.store.load(f"issue-{ref}").stage, "fix")
        # This root is not a git repository, so the base branch policy cannot be read: fail closed.
        self.assertEqual(code, EXIT_FAIL, out)
        self.assertIn("cannot read the base branch", out)

    def test_run_honours_stop_file_and_max_cycles(self):
        self.store.ensure()
        (self.store.dir / "stop").write_text("", encoding="utf-8")
        code, out = self.cli("run")
        self.assertEqual(code, EXIT_OK)
        self.assertIn("stopping", out)
        (self.store.dir / "stop").unlink()
        sleeps = []
        code, out = self.cli("run", "--max-cycles", "2", "--interval", "7", sleep=sleeps.append)
        self.assertEqual(code, EXIT_FAIL)  # each cycle fails closed here (no git base)
        self.assertEqual((out.count("--- cycle"), sleeps), (2, [7]))
        self.assertEqual(self.cli("run", "--interval", "-1")[0], EXIT_USAGE)

    def test_writes_refused_while_another_controller_holds_lease(self):
        self.store.create("issue-1", "1")
        with Lease(self.store.dir):
            code, out = self.cli("stop", "issue-1")
            self.assertEqual(code, EXIT_FAIL)
            self.assertIn("another controller", out)
            self.assertEqual(self.cli("cycle")[0], EXIT_FAIL)
        self.assertIsNone(self.store.load("issue-1").parked)


if __name__ == "__main__":
    unittest.main()
