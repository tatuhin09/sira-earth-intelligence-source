import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

GEN = 7


class LoopRecoveryGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "runtime").mkdir(mode=0o700)
        from sira.runtime import RuntimeStateStore

        self.store = RuntimeStateStore(self.root)
        self.store.save({
            "desired_state": "on", "worker_state": "running", "pid": os.getpid(),
            "started_at": "2026-10-13T00:00:00+00:00",
            "heartbeat_at": "2026-10-13T00:00:00+00:00", "generation": GEN,
        })
        self.calls = []

    def _run(self, recovery_result=None, recovery_exc=None):
        from sira.runtime import run_autonomous_loop

        def cycle_runner(*_a, **_k):
            self.calls.append(1)
            return {"status": "stopped_by_request", "outcome": "stop_requested",
                    "resource_usage": {"free_public_api_requests": 0,
                                       "metered_model_requests": 0}}

        kwargs = {"side_effect": recovery_exc} if recovery_exc else {"return_value": recovery_result}
        with patch("sira.runtime.recover_interrupted_cycle", **kwargs):
            return run_autonomous_loop(
                self.root, GEN, cycle_interval=0, sleep_fn=lambda _s: None,
                cycle_runner=cycle_runner,
            )

    def _assert_blocked(self, report):
        self.assertEqual(report["status"], "reconciliation_required", report)
        self.assertEqual(self.calls, [], "a cycle was started despite unresolved recovery")
        state, health = self.store._load_raw()
        self.assertEqual(health, "ok")
        self.assertEqual(state["desired_state"], "off")
        self.assertEqual(state["worker_state"], "error")

    def test_terminal_recovery_with_pending_journal_cleanup_blocks_loop(self):
        self._assert_blocked(self._run({
            "status": "recovered_terminal_cycle",
            "recovery_state": "journal_cleanup_pending",
            "journal_cleanup": "pending_recovery",
        }))

    def test_terminal_recovery_with_pending_barrier_cleanup_blocks_loop(self):
        self._assert_blocked(self._run({
            "status": "recovered_terminal_cycle",
            "recovery_state": "barrier_cleanup_pending",
            "journal_cleanup": "completed",
        }))

    def test_unknown_recovery_status_blocks_loop(self):
        self._assert_blocked(self._run({"status": "something_new"}))

    def test_recovery_exception_blocks_loop_and_is_visible(self):
        self._assert_blocked(self._run(recovery_exc=RuntimeError("conflicting evidence")))

    def test_completed_terminal_recovery_does_not_block(self):
        report = self._run({
            "status": "recovered_terminal_cycle",
            "recovery_state": "recovery_complete",
            "journal_cleanup": "completed",
        })
        self.assertEqual(report["status"], "stopped", report)
        self.assertEqual(self.calls, [1])

    def test_nothing_to_recover_does_not_block(self):
        report = self._run({"status": "nothing_to_recover"})
        self.assertEqual(report["status"], "stopped", report)
        self.assertEqual(self.calls, [1])

    def test_recovered_interrupted_cycle_does_not_block(self):
        report = self._run({"status": "recovered_interrupted_cycle"})
        self.assertEqual(report["status"], "stopped", report)
        self.assertEqual(self.calls, [1])


if __name__ == "__main__":
    unittest.main()
