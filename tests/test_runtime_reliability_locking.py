import errno
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

CONTENDER = """
import sys
from pathlib import Path
import sira.runtime_reliability as r
r.LOCK_TIMEOUT_SECONDS = 0.3
j = r.ActiveCycleJournal(Path(sys.argv[1]))
print(j.finish(status="completed", outcome="x"), flush=True)
"""


def fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


class ActiveCycleLockingTests(unittest.TestCase):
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

    def _start_holder(self):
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
        return proc

    def test_second_process_cannot_enter_while_lock_is_held(self):
        self._start_holder()
        try:
            result = subprocess.run(
                [sys.executable, "-c", CONTENDER, str(self.root)],
                capture_output=True,
                text=True,
                env=ENV,
                cwd=str(ROOT / "tests"),
                timeout=15,
            )
        except subprocess.TimeoutExpired:
            self.fail("contender blocked forever instead of failing closed")
        self.assertEqual(result.stdout.strip(), "False")

    def test_lock_acquire_times_out_with_timeout_error(self):
        from sira.runtime_reliability import ActiveCycleJournal

        self._start_holder()
        journal = ActiveCycleJournal(self.root)
        with self.assertRaises(TimeoutError):
            journal._locked_runtime(timeout=0.2)

    def test_lock_is_released_when_holder_exits_cleanly(self):
        from sira.runtime_reliability import ActiveCycleJournal

        holder = self._start_holder()
        holder.stdin.close()
        holder.wait(timeout=10)
        payload = ActiveCycleJournal(self.root).start(
            generation=1, cycle_id="sc_" + "c" * 32, phase="selection"
        )
        self.assertEqual(payload["phase"], "selection")

    def test_lock_is_released_when_holder_is_killed(self):
        from sira.runtime_reliability import ActiveCycleJournal

        holder = self._start_holder()
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=10)
        payload = ActiveCycleJournal(self.root).start(
            generation=1, cycle_id="sc_" + "d" * 32, phase="selection"
        )
        self.assertEqual(payload["phase"], "selection")

    def test_failed_flock_does_not_leak_descriptors(self):
        from sira.runtime_reliability import ActiveCycleJournal

        journal = ActiveCycleJournal(self.root)
        journal._locked_runtime  # attribute must exist
        before = fd_count()
        with patch(
            "sira.runtime_reliability.fcntl.flock",
            side_effect=OSError(errno.ENOLCK, "no locks available"),
        ):
            with self.assertRaises(OSError):
                journal._locked_runtime()
        self.assertEqual(fd_count(), before)

    def test_symlink_lock_file_is_refused_without_leak_or_creation(self):
        from sira.runtime_reliability import ActiveCycleJournal

        target = self.root / "elsewhere.lock"
        (self.root / "runtime" / ".active_cycle.lock").symlink_to(target)
        journal = ActiveCycleJournal(self.root)
        before = fd_count()
        with self.assertRaises(OSError):
            journal.start(generation=1, cycle_id="sc_" + "e" * 32, phase="selection")
        self.assertEqual(fd_count(), before)
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
