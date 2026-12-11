import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

GEN = 7


class LoopOwnershipGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "runtime").mkdir(mode=0o700)

    def _save_state(self, pid):
        from sira.runtime import RuntimeStateStore

        store = RuntimeStateStore(self.root)
        store.save({
            "desired_state": "on",
            "worker_state": "running",
            "pid": pid,
            "started_at": "2026-10-13T00:00:00+00:00",
            "heartbeat_at": "2026-10-13T00:00:00+00:00",
            "generation": GEN,
        })
        return store

    def test_loop_owned_by_another_pid_never_touches_the_journal(self):
        import sira.runtime_reliability as rr
        from sira.runtime import run_autonomous_loop

        journal = rr.ActiveCycleJournal(self.root)
        journal.start(generation=GEN, cycle_id="sc_" + "a" * 32, phase="research")
        before = journal.path.read_bytes()
        self._save_state(os.getpid() + 1)
        calls = []

        report = run_autonomous_loop(
            self.root, GEN, cycle_interval=0, sleep_fn=lambda _s: None,
            cycle_runner=lambda *a, **k: calls.append(1) or {},
        )

        self.assertEqual(report["status"], "ownership_not_acquired")
        self.assertEqual(calls, [])
        self.assertTrue(journal.path.exists(), "another owner's journal was removed")
        self.assertEqual(journal.path.read_bytes(), before)
        self.assertFalse((self.root / "runtime" / "recovery").exists())
        self.assertFalse((self.root / "runtime" / "last_recovery.json").exists())

    def test_reconciliation_required_blocks_loop_and_keeps_evidence(self):
        from sira.runtime import run_autonomous_loop

        marker = self.root / "runtime" / "active_cycle_cleanup_pending.json"
        marker.write_text("{}", encoding="utf-8")
        store = self._save_state(os.getpid())
        calls = []

        report = run_autonomous_loop(
            self.root, GEN, cycle_interval=0, sleep_fn=lambda _s: None,
            cycle_runner=lambda *a, **k: calls.append(1) or {},
        )

        self.assertEqual(report["status"], "reconciliation_required")
        self.assertEqual(report["cycles_completed"], 0)
        self.assertEqual(calls, [])
        self.assertTrue(marker.exists())
        state, health = store._load_raw()
        print("\nSTATE AFTER reconciliation_required:", health, state)


if __name__ == "__main__":
    unittest.main()
