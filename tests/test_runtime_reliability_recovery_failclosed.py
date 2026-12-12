import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

MARKER = "active_cycle_cleanup_pending.json"


class RecoveryFailClosedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "runtime").mkdir(mode=0o700)

    def test_unusable_lock_file_does_not_cause_journal_to_be_abandoned(self):
        import sira.runtime_reliability as rr

        journal = rr.ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id="sc_" + "a" * 32, phase="research")
        lock = self.root / "runtime" / ".active_cycle.lock"
        lock.unlink()
        lock.symlink_to(self.root / "nowhere")

        report = rr.recover_interrupted_cycle(self.root, recovered_by_generation=2)

        self.assertTrue(journal.path.exists(), "journal must be preserved")
        self.assertEqual(report.get("status"), "reconciliation_required", report)
        recovery_dir = self.root / "runtime" / "recovery"
        self.assertFalse(
            recovery_dir.exists() and any(recovery_dir.iterdir()),
            "no recovery artifact may be written when the journal cannot be locked",
        )

    def _assert_blocked_without_journal(self):
        import sira.runtime_reliability as rr

        report = rr.recover_interrupted_cycle(self.root, recovered_by_generation=2)
        self.assertEqual(report.get("status"), "reconciliation_required", report)

    def test_marker_as_directory_without_journal_blocks(self):
        (self.root / "runtime" / MARKER).mkdir()
        self._assert_blocked_without_journal()

    def test_malformed_marker_without_journal_blocks(self):
        (self.root / "runtime" / MARKER).write_text("{}", encoding="utf-8")
        self._assert_blocked_without_journal()

    def test_truncated_marker_without_journal_blocks(self):
        (self.root / "runtime" / MARKER).write_text('{"kind": "active_cy', encoding="utf-8")
        self._assert_blocked_without_journal()

    def test_dangling_symlink_marker_without_journal_blocks(self):
        (self.root / "runtime" / MARKER).symlink_to(self.root / "nowhere")
        self._assert_blocked_without_journal()


if __name__ == "__main__":
    unittest.main()
