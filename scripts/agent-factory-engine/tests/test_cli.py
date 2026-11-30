import io
import shutil
import tempfile
import unittest
from pathlib import Path

from af_engine import config as cfg
from af_engine.cli import EXIT_FAIL, EXIT_NOT_IMPLEMENTED, EXIT_OK, main
from af_engine.doctor import Host
from af_engine.lease import Lease
from af_engine.state import StateStore

from test_lock import copy_locked_tree

REPO = Path(__file__).resolve().parents[3]


def fake_host(missing=(), gh_auth_code=0, python=(3, 12, 0)):
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[:3] == ["gh", "auth", "status"]:
            return gh_auth_code, "You are not logged into any GitHub hosts." if gh_auth_code else "Logged in"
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

    def cli(self, *argv, host=None):
        out = io.StringIO()
        code = main(["--root", str(self.root), *argv], host=host or fake_host()[0], out=out)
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
        for name in ("python >= 3.11", "copilot on PATH", "gh authenticated", "harness lock", "forge url"):
            self.assertIn(f"[FAIL] {name}", out)
        self.assertIn("gh auth login", out)
        self.assertIn("[ok] engine config valid", out)
        self.assertIn("doctor: 4 ok, 5 failed", out)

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

    def test_status_shows_unreadable(self):
        self.store.ensure()
        (self.store.jobs_dir / "bad.json").write_text("{", encoding="utf-8")
        code, out = self.cli("status")
        self.assertIn("bad  UNREADABLE", out)
        self.assertIn("blocks new work", out)

    def test_cycle_recovers_then_reports_not_implemented(self):
        job = self.store.create("issue-1", "1")
        self.store.begin_intent(job, "claim", {})
        code, out = self.cli("cycle")
        self.assertEqual(code, EXIT_NOT_IMPLEMENTED)
        self.assertIn("loop not implemented yet", out)
        self.assertIn("1 parked", out)  # no forge yet, so the intent is unknown and the job parks
        self.assertEqual(self.store.load("issue-1").parked.kind, "auto")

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
