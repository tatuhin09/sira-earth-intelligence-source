import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

MARKER = "active_cycle_cleanup_pending.json"


class AuditTwoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "runtime").mkdir(mode=0o700)

    def test_fsync_failure_in_remove_if_unchanged_does_not_erase_uncertainty(self):
        import sira.runtime_reliability as rr

        journal = rr.ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id="sc_" + "a" * 32, phase="research")
        expected = journal.read()

        state = {"unlinked": False}
        real_unlink, real_fsync = os.unlink, os.fsync

        def tracking_unlink(path, *args, **kwargs):
            result = real_unlink(path, *args, **kwargs)
            if path == "active_cycle.json":
                state["unlinked"] = True
            return result

        def failing_dir_fsync(fd):
            if state["unlinked"] and stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(5, "injected directory fsync failure")
            return real_fsync(fd)

        with patch("sira.runtime_reliability.os.unlink", side_effect=tracking_unlink), \
             patch("sira.runtime_reliability.os.fsync", side_effect=failing_dir_fsync):
            result = journal.remove_if_unchanged(expected)

        self.assertFalse(result)
        marker = self.root / "runtime" / MARKER
        self.assertTrue(
            journal.path.exists() or marker.exists(),
            "journal and marker both gone: uncertainty was erased",
        )
        report = rr.recover_interrupted_cycle(self.root, recovered_by_generation=2)
        self.assertNotEqual(report.get("status"), "nothing_to_recover", report)

    def test_remove_if_unchanged_with_missing_journal_and_marker_is_not_success(self):
        import sira.runtime_reliability as rr

        journal = rr.ActiveCycleJournal(self.root)
        pending = {
            "schema_version": 1,
            "kind": "active_cycle_cleanup_pending",
            "status": "reconciliation_required",
            "cycle_id": "sc_" + "b" * 32,
            "journal": str(journal.path),
        }
        (self.root / "runtime" / MARKER).write_text(json.dumps(pending), encoding="utf-8")
        self.assertFalse(journal.remove_if_unchanged({"kind": "active_autonomous_cycle"}))

    def test_abandon_path_is_idempotent_after_interruption(self):
        import sira.runtime_reliability as rr

        journal = rr.ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id="sc_" + "c" * 32, phase="research")

        with patch.object(rr.ActiveCycleJournal, "remove_if_unchanged", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                rr.recover_interrupted_cycle(self.root, recovered_by_generation=2)
        self.assertTrue(journal.path.exists())

        report = rr.recover_interrupted_cycle(self.root, recovered_by_generation=3)
        self.assertEqual(report.get("status"), "recovered_interrupted_cycle", report)
        self.assertFalse(journal.path.exists())


if __name__ == "__main__":
    unittest.main()
