import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

MARKER = "active_cycle_cleanup_pending.json"


class FinishMarkerRaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "runtime").mkdir(mode=0o700)

    def test_marker_vanishing_during_read_is_not_reported_as_success(self):
        import sira.runtime_reliability as rr

        cycle_id = "sc_" + "a" * 32
        journal = rr.ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id=cycle_id, phase="selection")
        pending = {
            "schema_version": 1,
            "kind": "active_cycle_cleanup_pending",
            "status": "reconciliation_required",
            "cycle_id": cycle_id,
            "journal": str(journal.path),
        }
        (self.root / "runtime" / MARKER).write_text(json.dumps(pending), encoding="utf-8")

        real = rr._read_json_nofollow_at

        def racing(dir_fd, name):
            if name == MARKER:
                os.unlink(name, dir_fd=dir_fd)
                raise FileNotFoundError(2, "removed concurrently")
            return real(dir_fd, name)

        with patch("sira.runtime_reliability._read_json_nofollow_at", side_effect=racing):
            result = journal.finish(status="completed", outcome="x")

        self.assertTrue(journal.path.exists(), "journal must still be present")
        self.assertFalse(result, "finish() must not report success while the journal exists")


if __name__ == "__main__":
    unittest.main()
