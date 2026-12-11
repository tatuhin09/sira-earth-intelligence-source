import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

MARKER = "active_cycle_cleanup_pending.json"


class FinishIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "runtime").mkdir(mode=0o700)

    def _journal_with_stuck_marker(self):
        from sira.runtime_reliability import ActiveCycleJournal

        journal = ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id="sc_" + "a" * 32, phase="selection")
        real_unlink = os.unlink

        def failing(path, *args, **kwargs):
            if path == MARKER:
                raise OSError(5, "injected I/O error")
            return real_unlink(path, *args, **kwargs)

        with patch("sira.runtime_reliability.os.unlink", side_effect=failing):
            first = journal.finish(status="completed", outcome="x")
        self.assertFalse(first)
        self.assertTrue((self.root / "runtime" / MARKER).exists())
        self.assertFalse(journal.path.exists())
        return journal

    def test_retry_finish_with_stuck_marker_does_not_report_success(self):
        journal = self._journal_with_stuck_marker()
        self.assertFalse(journal.finish(status="completed", outcome="x"))
        self.assertTrue((self.root / "runtime" / MARKER).exists())

    def test_recovery_still_requires_reconciliation_after_retry(self):
        from sira.runtime_reliability import recover_interrupted_cycle

        journal = self._journal_with_stuck_marker()
        journal.finish(status="completed", outcome="x")
        report = recover_interrupted_cycle(self.root, recovered_by_generation=2)
        self.assertEqual(report["status"], "reconciliation_required")

    def test_finish_with_no_journal_and_no_marker_is_still_true(self):
        from sira.runtime_reliability import ActiveCycleJournal

        journal = ActiveCycleJournal(self.root)
        self.assertTrue(journal.finish(status="completed", outcome="x"))

    def test_finish_with_no_journal_and_marker_as_directory_is_false(self):
        from sira.runtime_reliability import ActiveCycleJournal

        (self.root / "runtime" / MARKER).mkdir()
        journal = ActiveCycleJournal(self.root)
        self.assertFalse(journal.finish(status="completed", outcome="x"))


if __name__ == "__main__":
    unittest.main()
