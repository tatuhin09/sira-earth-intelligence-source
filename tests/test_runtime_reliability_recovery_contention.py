import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
ENV = {**os.environ, "PYTHONPATH": str(ROOT / "src")}

HOLDER = """
import sys
from pathlib import Path
from sira.runtime_reliability import ActiveCycleJournal
j = ActiveCycleJournal(Path(sys.argv[1]))
j._locked_runtime()
print("READY", flush=True)
sys.stdin.read()
"""


class RecoveryUnderLockContentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "runtime").mkdir(mode=0o700)

    def _reap(self, proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for pipe in (proc.stdin, proc.stdout):
            if pipe:
                pipe.close()

    def test_lock_contention_during_recovery_fails_closed_and_keeps_journal(self):
        import sira.runtime_reliability as rr

        journal = rr.ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id="sc_" + "a" * 32, phase="research")

        proc = subprocess.Popen(
            [sys.executable, "-c", HOLDER, str(self.root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=ENV,
            cwd=str(ROOT / "tests"),
        )
        self.addCleanup(self._reap, proc)
        self.assertEqual(proc.stdout.readline().strip(), "READY")

        old_timeout = rr.LOCK_TIMEOUT_SECONDS
        rr.LOCK_TIMEOUT_SECONDS = 0.2
        self.addCleanup(setattr, rr, "LOCK_TIMEOUT_SECONDS", old_timeout)

        report = rr.recover_interrupted_cycle(self.root, recovered_by_generation=2)

        self.assertTrue(journal.path.exists(), "journal must be preserved")
        self.assertEqual(report.get("status"), "reconciliation_required", report)
        recovery_dir = self.root / "runtime" / "recovery"
        self.assertFalse(
            recovery_dir.exists() and any(recovery_dir.iterdir()),
            "no recovery artifact may be written while the journal is locked by another process",
        )


if __name__ == "__main__":
    unittest.main()
