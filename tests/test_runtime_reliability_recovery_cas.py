import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


class RecoveryDoesNotDeleteChangedJournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "runtime").mkdir(mode=0o700)

    def test_journal_advanced_by_live_process_during_recovery_is_kept(self):
        import sira.runtime_reliability as rr

        journal = rr.ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id="sc_" + "a" * 32, phase="research")
        real = rr._write_recovery_artifact_if_absent

        def live_update(*args, **kwargs):
            journal.update("research_progress")  # a live owner advances the cycle
            return real(*args, **kwargs)

        with patch(
            "sira.runtime_reliability._write_recovery_artifact_if_absent",
            side_effect=live_update,
        ):
            report = rr.recover_interrupted_cycle(self.root, recovered_by_generation=2)

        self.assertTrue(journal.path.exists(), "a live journal must not be deleted")
        self.assertEqual(report.get("status"), "reconciliation_required", report)

    def test_unchanged_journal_is_still_archived_and_removed(self):
        import sira.runtime_reliability as rr

        journal = rr.ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id="sc_" + "b" * 32, phase="research")
        report = rr.recover_interrupted_cycle(self.root, recovered_by_generation=2)
        self.assertEqual(report.get("status"), "recovered_interrupted_cycle", report)
        self.assertFalse(journal.path.exists())


if __name__ == "__main__":
    unittest.main()
