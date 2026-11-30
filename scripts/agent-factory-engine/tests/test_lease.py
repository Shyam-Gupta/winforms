import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from af_engine.lease import Lease, LeaseHeld

PKG = Path(__file__).resolve().parents[1]


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name) / ".factory"

    def tearDown(self):
        self._tmp.cleanup()

    def test_second_handle_in_same_process_fails_fast(self):
        with Lease(self.dir):
            with self.assertRaisesRegex(LeaseHeld, "another controller"):
                Lease(self.dir).acquire()
        with Lease(self.dir) as again:
            self.assertTrue(again.held)

    def test_other_process_fails_while_held_and_succeeds_after(self):
        code = (
            "import sys; from pathlib import Path; from af_engine.lease import Lease, LeaseHeld\n"
            "try:\n    Lease(Path(sys.argv[1])).acquire()\nexcept LeaseHeld:\n    sys.exit(7)\n"
        )

        def attempt():
            return subprocess.run([sys.executable, "-c", code, str(self.dir)], cwd=PKG, timeout=60).returncode

        with Lease(self.dir):
            self.assertEqual(attempt(), 7)
        self.assertEqual(attempt(), 0)

    def test_lease_released_when_holder_dies(self):
        code = (
            "import os, sys; from pathlib import Path; from af_engine.lease import Lease\n"
            "Lease(Path(sys.argv[1])).acquire(); os._exit(0)\n"
        )
        subprocess.run([sys.executable, "-c", code, str(self.dir)], cwd=PKG, timeout=60, check=True)
        with Lease(self.dir) as lease:
            self.assertTrue(lease.held)


if __name__ == "__main__":
    unittest.main()
