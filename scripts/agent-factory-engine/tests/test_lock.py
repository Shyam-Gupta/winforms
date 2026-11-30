import hashlib
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path

from af_engine import lock

REPO = Path(__file__).resolve().parents[3]


def copy_locked_tree(dst: Path) -> list[str]:
    data = tomllib.loads((REPO / lock.LOCK_PATH).read_text(encoding="utf-8"))
    (dst / ".agent-factory").mkdir()
    shutil.copyfile(REPO / lock.LOCK_PATH, dst / lock.LOCK_PATH)
    for f in data["files"]:
        target = dst / data["vendored"] / f
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / data["vendored"] / f, target)
    return data["files"]


class LockTests(unittest.TestCase):
    def test_repo_lock_matches_vendored_files(self):
        r = lock.check(REPO)
        self.assertTrue(r.ok, f"expected {r.expected}, computed {r.actual}")

    def test_detects_tampering(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            files = copy_locked_tree(root)
            self.assertTrue(lock.check(root).ok)
            target = root / "scripts" / "agent-factory" / files[-1]
            target.write_bytes(target.read_bytes() + b" ")
            self.assertFalse(lock.check(root).ok)

    def test_missing_file_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            files = copy_locked_tree(root)
            (root / "scripts" / "agent-factory" / files[0]).unlink()
            with self.assertRaisesRegex(lock.LockError, "cannot read"):
                lock.check(root)

    def test_escaping_paths_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".agent-factory").mkdir()
            (root / lock.LOCK_PATH).write_text(
                'source = "s"\ncommit = "c"\nvendored = "v"\nfiles = ["../x"]\nsha256 = "' + "0" * 64 + '"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(lock.LockError, "relative path"):
                lock.check(root)

    def test_hash_format(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base / "a").write_bytes(b"x")
            inner = hashlib.sha256(b"x").hexdigest()
            self.assertEqual(lock.compute_hash(base, ["a"]), hashlib.sha256(f"a\n{inner}\n".encode()).hexdigest())


if __name__ == "__main__":
    unittest.main()
