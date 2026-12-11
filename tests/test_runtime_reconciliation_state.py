import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

GEN = 7


class ReconciliationStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "runtime").mkdir(mode=0o700)

    def _store(self, pid):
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

    def _run(self):
        from sira.runtime import run_autonomous_loop

        return run_autonomous_loop(
            self.root, GEN, cycle_interval=0, sleep_fn=lambda _s: None,
            cycle_runner=lambda *a, **k: {},
        )

    def test_reconciliation_required_leaves_visible_error_state_not_stale_worker(self):
        marker = self.root / "runtime" / "active_cycle_cleanup_pending.json"
        marker.write_text("{}", encoding="utf-8")
        store = self._store(os.getpid())

        report = self._run()

        self.assertEqual(report["status"], "reconciliation_required")
        self.assertTrue(marker.exists(), "evidence must be preserved")
        state, health = store._load_raw()
        self.assertEqual(health, "ok")
        self.assertEqual(state["desired_state"], "off")
        self.assertEqual(state["worker_state"], "error")
        self.assertIsNone(state["pid"])
        status = store.status()
        self.assertNotEqual(status["state_health"], "stale_worker")
        self.assertEqual(status["effective_state"], "stopped")

    def test_other_owner_state_is_not_modified_on_ownership_failure(self):
        store = self._store(os.getpid() + 1)
        before, _ = store._load_raw()
        report = self._run()
        self.assertEqual(report["status"], "ownership_not_acquired")
        after, _ = store._load_raw()
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
