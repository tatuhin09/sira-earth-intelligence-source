import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
ENV = {**os.environ, "PYTHONPATH": str(ROOT / "src")}

MARKER = "active_cycle_cleanup_pending.json"
JOURNAL = "active_cycle.json"

CHILD = """
import os, sys
from pathlib import Path
import sira.runtime_reliability as r

root = Path(sys.argv[1])
target = sys.argv[2]
real_unlink = os.unlink

def hook(path, *args, **kwargs):
    if path == target:
        print("READY", flush=True)
        sys.stdin.read()          # parent will SIGKILL us here
    return real_unlink(path, *args, **kwargs)

os.unlink = hook
j = r.ActiveCycleJournal(root)
j.start(generation=1, cycle_id="sc_" + "a" * 32, phase="selection")
j.finish(status="completed", outcome="x")
"""


class CrashPointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "runtime").mkdir(mode=0o700)

    def _crash_at(self, target_name):
        proc = subprocess.Popen(
            [sys.executable, "-c", CHILD, str(self.root), target_name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=ENV,
            cwd=str(ROOT / "tests"),
        )
        try:
            self.assertEqual(proc.stdout.readline().strip(), "READY")
            proc.send_signal(signal.SIGKILL)
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdin.close()
            proc.stdout.close()

    def _recover_twice(self):
        import sira.runtime_reliability as rr

        reports = []
        for generation in (2, 3):
            reports.append(rr.recover_interrupted_cycle(self.root, recovered_by_generation=generation))
        return reports

    def _assert_never_silently_clean(self, reports):
        marker = self.root / "runtime" / MARKER
        if marker.exists():
            for report in reports:
                self.assertNotEqual(
                    report.get("status"),
                    "nothing_to_recover",
                    "recovery reported clean while a cleanup-pending marker still exists",
                )
                self.assertEqual(report.get("status"), "reconciliation_required", report)

    def test_crash_after_marker_written_before_journal_removed(self):
        self._crash_at(JOURNAL)
        self.assertTrue((self.root / "runtime" / MARKER).exists())
        reports = self._recover_twice()
        print("\n[crash point A] reports:", [r.get("status") for r in reports],
              "| marker exists:", (self.root / "runtime" / MARKER).exists(),
              "| journal exists:", (self.root / "runtime" / JOURNAL).exists())
        self.assertTrue(
            (self.root / "runtime" / JOURNAL).exists(),
            "journal must be preserved as evidence while the marker exists",
        )
        self._assert_never_silently_clean(reports)

    def test_crash_after_journal_removed_before_marker_removed(self):
        self._crash_at(MARKER)
        self.assertFalse((self.root / "runtime" / JOURNAL).exists())
        self.assertTrue((self.root / "runtime" / MARKER).exists())
        reports = self._recover_twice()
        print("\n[crash point B] reports:", [r.get("status") for r in reports])
        self.assertEqual(reports[0].get("status"), "reconciliation_required", reports[0])
        self._assert_never_silently_clean(reports)


if __name__ == "__main__":
    unittest.main()
