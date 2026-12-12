import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import sys
import io
import hashlib
import threading
from contextlib import redirect_stdout
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


class RuntimeReliabilityStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_metered_budget_enforces_min_interval_and_rolling_limit(self):
        from sira.runtime_reliability import RuntimeReliabilityStore

        store = RuntimeReliabilityStore(self.root)
        first = store.metered_budget(now_epoch=1000.0)
        self.assertTrue(first["allowed"])
        store.record_metered_attempt(now_epoch=1000.0)

        too_soon = store.metered_budget(now_epoch=1050.0)
        self.assertFalse(too_soon["allowed"])
        self.assertEqual(too_soon["reason"], "minimum_interval")
        self.assertGreater(too_soon["retry_after_seconds"], 0)

        store.record_metered_attempt(now_epoch=1200.0)
        store.record_metered_attempt(now_epoch=1400.0)
        exhausted = store.metered_budget(now_epoch=1500.0)
        self.assertFalse(exhausted["allowed"])
        self.assertEqual(exhausted["reason"], "rolling_budget_exhausted")

        reopened = store.metered_budget(now_epoch=2001.0)
        self.assertTrue(reopened["allowed"])

    def test_transient_failures_back_off_exponentially_and_success_resets_streak(self):
        from sira.runtime_reliability import RuntimeReliabilityStore

        store = RuntimeReliabilityStore(self.root)
        first = store.record_cycle({"status": "completed", "outcome": "http_503"}, now_epoch=1000.0)
        second = store.record_cycle({"status": "completed", "outcome": "http_503"}, now_epoch=1030.0)
        self.assertEqual(first["failure_class"], "transient_external")
        self.assertGreater(second["delay_seconds"], first["delay_seconds"])

        success = store.record_cycle({"status": "completed", "outcome": "promotion_committed"}, now_epoch=1200.0)
        self.assertEqual(success["failure_class"], "none")
        self.assertEqual(success["transient_streak"], 0)

    def test_configuration_failure_uses_long_cooldown_but_is_not_terminal(self):
        from sira.runtime_reliability import RuntimeReliabilityStore

        store = RuntimeReliabilityStore(self.root)
        decision = store.record_cycle(
            {"status": "completed", "outcome": "missing_model_key", "error": {"type": "ValueError"}},
            now_epoch=1000.0,
        )
        self.assertEqual(decision["failure_class"], "configuration")
        self.assertGreaterEqual(decision["delay_seconds"], 900)
        self.assertTrue(decision["worker_should_continue"])


class InterruptedCycleRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_absent_recovery_intent_is_idempotently_ignored(self):
        from sira.runtime_reliability import _clear_recovery_intent, _read_recovery_intent

        self.assertIsNone(_read_recovery_intent(self.root))
        self.assertTrue(_clear_recovery_intent(self.root, "sc_" + "0" * 32))

    def test_dangling_recovery_intent_symlink_is_blocking(self):
        from sira.runtime_reliability import _read_recovery_intent

        intent_path = self.root / "runtime/recovery/reconciliation_intent.json"
        intent_path.parent.mkdir(parents=True, exist_ok=True)
        intent_path.symlink_to(self.root / "missing-intent.json")

        intent = _read_recovery_intent(self.root)
        self.assertEqual(intent["status"], "reconciliation_required")
        self.assertEqual(intent["reason"], "recovery_intent_invalid_file")

    def test_dangling_recovery_intent_symlink_blocks_nothing_to_recover(self):
        from sira.runtime_reliability import recover_interrupted_cycle

        intent_path = self.root / "runtime/recovery/reconciliation_intent.json"
        intent_path.parent.mkdir(parents=True, exist_ok=True)
        intent_path.symlink_to(self.root / "missing-intent.json")

        report = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertEqual(report["status"], "reconciliation_required")
        self.assertEqual(report["reason"], "recovery_intent_invalid_file")

    def test_dangling_recovery_intent_symlink_cannot_be_cleared(self):
        from sira.runtime_reliability import _clear_recovery_intent

        intent_path = self.root / "runtime/recovery/reconciliation_intent.json"
        intent_path.parent.mkdir(parents=True, exist_ok=True)
        intent_path.symlink_to(self.root / "missing-intent.json")

        self.assertFalse(_clear_recovery_intent(self.root, "sc_" + "0" * 32))
        self.assertTrue(intent_path.is_symlink())

    def test_dangling_recovery_intent_symlink_cannot_be_overwritten(self):
        from sira.runtime_reliability import _persist_recovery_intent

        intent_path = self.root / "runtime/recovery/reconciliation_intent.json"
        intent_path.parent.mkdir(parents=True, exist_ok=True)
        target = self.root / "protected-intent-target.json"
        intent_path.symlink_to(target)
        intent = {
            "schema_version": 1,
            "kind": "autonomous_recovery_intent",
            "status": "reconciliation_required",
            "cycle_id": "sc_" + "2" * 32,
            "recovery_artifact": str(self.root / "runtime/recovery/rr_missing.json"),
            "recovery_artifact_sha256": "0" * 64,
        }

        with self.assertRaises(RuntimeError):
            _persist_recovery_intent(self.root, intent)
        self.assertFalse(target.exists())
        self.assertTrue(intent_path.is_symlink())

    def test_valid_recovery_intent_cleanup_failure_remains_blocking(self):
        from sira.runtime_reliability import (
            _clear_recovery_intent,
            _persist_recovery_intent,
            _read_recovery_intent,
        )

        artifact = self.root / "runtime/recovery/rr_fixture.json"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("validated recovery evidence\n", encoding="utf-8")
        cycle_id = "sc_" + "1" * 32
        intent = {
            "schema_version": 1,
            "kind": "autonomous_recovery_intent",
            "status": "reconciliation_required",
            "cycle_id": cycle_id,
            "recovery_artifact": str(artifact),
            "recovery_artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        }
        _persist_recovery_intent(self.root, intent)

        with patch("sira.runtime_reliability.os.unlink", side_effect=OSError("injected intent cleanup failure")):
            self.assertFalse(_clear_recovery_intent(self.root, cycle_id))
        self.assertIsNotNone(_read_recovery_intent(self.root))

    def test_recovery_intent_artifact_symlink_is_rejected_before_digest_use(self):
        from sira.runtime_reliability import _read_recovery_intent

        recovery = self.root / "runtime/recovery"
        recovery.mkdir(parents=True, exist_ok=True)
        target = self.root / "outside-recovery-evidence.json"
        target.write_text("outside evidence\n", encoding="utf-8")
        artifact = recovery / "rr_symlink.json"
        try:
            artifact.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        intent_path = recovery / "reconciliation_intent.json"
        intent_path.write_text(json.dumps({
            "schema_version": 1,
            "kind": "autonomous_recovery_intent",
            "status": "reconciliation_required",
            "cycle_id": "sc_" + "3" * 32,
            "recovery_artifact": str(artifact),
            "recovery_artifact_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        }), encoding="utf-8")

        intent = _read_recovery_intent(self.root)
        self.assertEqual(intent["reason"], "recovery_intent_evidence_invalid")
        self.assertEqual(target.read_text(encoding="utf-8"), "outside evidence\n")

    def test_recovery_artifact_write_rejects_symlink_without_touching_target(self):
        from sira.runtime_reliability import _write_recovery_artifact_if_absent

        recovery = self.root / "runtime/recovery"
        recovery.mkdir(parents=True, exist_ok=True)
        target = self.root / "outside-recovery.json"
        target.write_text("protected\n", encoding="utf-8")
        artifact = recovery / "rr_symlink-write.json"
        try:
            artifact.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")

        with self.assertRaises((OSError, RuntimeError)):
            _write_recovery_artifact_if_absent(
                self.root,
                artifact,
                {"kind": "autonomous_cycle_recovery"},
            )
        self.assertEqual(target.read_text(encoding="utf-8"), "protected\n")

    def test_recovery_artifact_write_preserves_conflicting_existing_record(self):
        from sira.runtime_reliability import _write_recovery_artifact_if_absent

        artifact = self.root / "runtime/recovery/rr_conflicting-write.json"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        original = {"kind": "autonomous_cycle_recovery", "cycle_id": "sc_original"}
        artifact.write_text(json.dumps(original), encoding="utf-8")

        with self.assertRaises(RuntimeError):
            _write_recovery_artifact_if_absent(
                self.root,
                artifact,
                {"kind": "autonomous_cycle_recovery", "cycle_id": "sc_other"},
            )
        self.assertEqual(json.loads(artifact.read_text(encoding="utf-8")), original)

    def test_recovery_runtime_ancestor_symlink_fails_closed(self):
        from sira.runtime_reliability import _read_recovery_intent

        outside = self.root / "outside-runtime"
        (outside / "recovery").mkdir(parents=True, exist_ok=True)
        runtime = self.root / "runtime"
        try:
            runtime.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")

        intent = _read_recovery_intent(self.root)
        self.assertEqual(intent["status"], "reconciliation_required")
        self.assertEqual(intent["reason"], "recovery_intent_unreadable")

    def test_competing_intent_writer_cannot_replace_conflicting_evidence(self):
        from sira.runtime_reliability import _persist_recovery_intent

        artifact = self.root / "runtime/recovery/rr_conflict.json"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("evidence\n", encoding="utf-8")
        cycle_id = "sc_" + "4" * 32
        intent = {
            "schema_version": 1,
            "kind": "autonomous_recovery_intent",
            "status": "reconciliation_required",
            "cycle_id": cycle_id,
            "recovery_artifact": str(artifact),
            "recovery_artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        }
        conflicting = {**intent, "cycle_id": "sc_" + "5" * 32}
        original = __import__(
            "sira.runtime_reliability", fromlist=["_write_json_exclusive_nofollow_at"]
        )._write_json_exclusive_nofollow_at

        def compete(dir_fd, name, payload):
            original(dir_fd, name, conflicting)
            raise FileExistsError(name)

        with patch(
            "sira.runtime_reliability._write_json_exclusive_nofollow_at",
            side_effect=compete,
        ):
            with self.assertRaises(RuntimeError):
                _persist_recovery_intent(self.root, intent)

    def test_intent_fsync_failure_leaves_recovery_blocking(self):
        from sira.runtime_reliability import _persist_recovery_intent, _read_recovery_intent

        artifact = self.root / "runtime/recovery/rr_fsync.json"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("evidence\n", encoding="utf-8")
        intent = {
            "schema_version": 1,
            "kind": "autonomous_recovery_intent",
            "status": "reconciliation_required",
            "cycle_id": "sc_" + "6" * 32,
            "recovery_artifact": str(artifact),
            "recovery_artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        }
        with patch(
            "sira.runtime_reliability.os.fsync",
            side_effect=OSError("injected fsync failure"),
        ):
            with self.assertRaises(OSError):
                _persist_recovery_intent(self.root, intent)
        self.assertEqual(_read_recovery_intent(self.root)["status"], "reconciliation_required")

    def test_intent_cleanup_fsync_failure_restores_blocking_intent(self):
        from sira.runtime_reliability import (
            _clear_recovery_intent,
            _persist_recovery_intent,
            _read_recovery_intent,
        )

        artifact = self.root / "runtime/recovery/rr_cleanup-fsync.json"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("evidence\n", encoding="utf-8")
        cycle_id = "sc_" + "7" * 32
        intent = {
            "schema_version": 1,
            "kind": "autonomous_recovery_intent",
            "status": "reconciliation_required",
            "cycle_id": cycle_id,
            "recovery_artifact": str(artifact),
            "recovery_artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        }
        _persist_recovery_intent(self.root, intent)
        real_fsync = __import__("sira.runtime_reliability", fromlist=["os"]).os.fsync
        calls = {"count": 0}

        def fail_directory_fsync(fd):
            calls["count"] += 1
            if calls["count"] > 1:
                return real_fsync(fd)
            raise OSError("injected cleanup directory fsync failure")

        with patch("sira.runtime_reliability.os.fsync", side_effect=fail_directory_fsync):
            self.assertFalse(_clear_recovery_intent(self.root, cycle_id))
        self.assertEqual(_read_recovery_intent(self.root)["cycle_id"], cycle_id)

    def test_dangling_recovery_intent_blocks_in_fresh_python_process(self):
        intent_path = self.root / "runtime/recovery/reconciliation_intent.json"
        intent_path.parent.mkdir(parents=True, exist_ok=True)
        intent_path.symlink_to(self.root / "missing-intent.json")
        script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from sira.runtime_reliability import recover_interrupted_cycle\n"
            "print(json.dumps(recover_interrupted_cycle(Path(sys.argv[1]), "
            "recovered_by_generation=9)))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(self.root)],
            cwd=str(ROOT / "tests"),
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            capture_output=True,
            text=True,
            check=True,
        )
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "reconciliation_required")
        self.assertEqual(report["reason"], "recovery_intent_invalid_file")

    def test_interrupted_cycle_is_archived_and_not_resumed_mid_transaction(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        journal = ActiveCycleJournal(self.root)
        active = journal.start(generation=4, cycle_id="sc_" + "a" * 32, phase="research")
        journal.update("writer_handoff")
        report = recover_interrupted_cycle(self.root, recovered_by_generation=5)

        self.assertEqual(report["status"], "recovered_interrupted_cycle")
        self.assertEqual(report["action"], "abandoned_and_reselect")
        self.assertEqual(report["interrupted_cycle_id"], active["cycle_id"])
        self.assertEqual(report["interrupted_phase"], "writer_handoff")
        self.assertFalse(journal.path.exists())
        archived = Path(report["artifact"])
        self.assertTrue(archived.is_file())
        payload = json.loads(archived.read_text(encoding="utf-8"))
        self.assertEqual(payload["action"], "abandoned_and_reselect")

    def test_cleanly_finished_cycle_leaves_nothing_to_recover(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id="sc_" + "b" * 32, phase="selection")
        journal.finish(status="completed", outcome="promotion_committed")
        report = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertEqual(report["status"], "nothing_to_recover")

    def test_active_journal_symlink_is_rejected_and_blocks_recovery(self):
        from sira.runtime_reliability import recover_interrupted_cycle

        runtime = self.root / "runtime"
        runtime.mkdir(parents=True, exist_ok=True)
        target = self.root / "outside-journal.json"
        target.write_text(json.dumps({"kind": "active_autonomous_cycle"}), encoding="utf-8")
        journal = runtime / "active_cycle.json"
        try:
            journal.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")

        report = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertEqual(report["status"], "reconciliation_required")
        self.assertEqual(report["reason"], "active_cycle_journal_invalid")

    def test_active_journal_start_is_exclusive(self):
        from sira.runtime_reliability import ActiveCycleJournal

        journal = ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id="sc_" + "f" * 32, phase="selection")
        with self.assertRaises(RuntimeError):
            journal.start(generation=2, cycle_id="sc_" + "e" * 32, phase="selection")

    def test_active_journal_cleanup_fsync_failure_restores_journal(self):
        from sira.runtime_reliability import ActiveCycleJournal

        journal = ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id="sc_" + "1" * 32, phase="selection")
        real_fsync = os.fsync
        calls = {"count": 0}

        def fail_directory_fsync(fd):
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError("injected directory fsync failure")
            return real_fsync(fd)

        with patch("sira.runtime_reliability.os.fsync", side_effect=fail_directory_fsync):
            self.assertFalse(journal.finish(status="completed", outcome="done"))
        self.assertTrue(journal.path.is_file())

    def test_competing_journal_updates_are_serialized(self):
        from sira.runtime_reliability import ActiveCycleJournal

        journal = ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id="sc_" + "2" * 32, phase="selection")
        entered = threading.Event()
        release = threading.Event()
        original_replace = __import__(
            "sira.runtime_reliability",
            fromlist=["_write_json_replace_nofollow_at"],
        )._write_json_replace_nofollow_at

        def paused_replace(directory_fd, name, payload):
            entered.set()
            self.assertTrue(release.wait(timeout=5))
            return original_replace(directory_fd, name, payload)

        with patch(
            "sira.runtime_reliability._write_json_replace_nofollow_at",
            side_effect=paused_replace,
        ):
            first = threading.Thread(
                target=journal.update,
                args=("first",),
                kwargs={"opportunity_id": "op_first"},
            )
            first.start()
            self.assertTrue(entered.wait(timeout=5))
            second_result = []

            def run_second():
                second_result.append(
                    journal.update("second", research_id="or_second")
                )

            second = threading.Thread(target=run_second)
            second.start()
            release.set()
            first.join(timeout=5)
            second.join(timeout=5)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(second_result[0]["opportunity_id"], "op_first")
        self.assertEqual(journal.read()["research_id"], "or_second")

    def test_cleanup_restoration_failure_leaves_blocking_marker(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        journal = ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id="sc_" + "3" * 32, phase="selection")
        original_exclusive = __import__(
            "sira.runtime_reliability",
            fromlist=["_write_json_exclusive_nofollow_at"],
        )._write_json_exclusive_nofollow_at
        real_fsync = os.fsync
        calls = {"count": 0}

        def fail_after_unlink(fd):
            calls["count"] += 1
            if calls["count"] == 3:
                raise OSError("injected cleanup directory fsync failure")
            return real_fsync(fd)

        def fail_restore(directory_fd, name, payload):
            if name == "active_cycle.json":
                raise OSError("injected journal restoration failure")
            return original_exclusive(directory_fd, name, payload)

        with patch("sira.runtime_reliability.os.fsync", side_effect=fail_after_unlink):
            with patch(
                "sira.runtime_reliability._write_json_exclusive_nofollow_at",
                side_effect=fail_restore,
            ):
                self.assertFalse(journal.finish(status="completed", outcome="done"))

        self.assertTrue(
            (self.root / "runtime" / "active_cycle_cleanup_pending.json").is_file()
        )
        report = recover_interrupted_cycle(self.root, recovered_by_generation=2)
        self.assertEqual(report["status"], "reconciliation_required")
        self.assertEqual(report["reason"], "active_cycle_cleanup_pending")

    def test_cleanup_blocking_marker_failure_preserves_journal(self):
        from sira.runtime_reliability import ActiveCycleJournal

        journal = ActiveCycleJournal(self.root)
        journal.start(generation=1, cycle_id="sc_" + "4" * 32, phase="selection")

        def fail_marker(_directory_fd, name, _payload):
            if name == "active_cycle_cleanup_pending.json":
                raise OSError("injected marker persistence failure")
            raise AssertionError(name)

        with patch(
            "sira.runtime_reliability._write_json_exclusive_nofollow_at",
            side_effect=fail_marker,
        ):
            self.assertFalse(journal.finish(status="completed", outcome="done"))
        self.assertTrue(journal.path.is_file())

    def test_terminal_cycle_recovery_reconstructs_missing_last_cycle_idempotently(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        cycle_id = "sc_" + "c" * 32
        handoff_id = "ohf_" + "d" * 32
        outcome_dir = self.root / "improvements/outcomes"
        handoff_dir = self.root / "improvements/opportunities/handoffs"
        outcome_dir.mkdir(parents=True)
        handoff_dir.mkdir(parents=True)
        outcome_path = outcome_dir / f"{handoff_id}.json"
        outcome_payload = {
            "handoff_id": handoff_id,
            "opportunity_id": "op_fixture",
            "research_id": "or_fixture",
            "outcome": "promotion_committed",
            "promotion_performed": True,
            "promotion": {
                "status": "promoted",
                "decision_code": "engineering_promotion_committed",
                "promotion_performed": True,
            },
        }
        outcome_path.write_text(
            json.dumps(outcome_payload, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        handoff_payload = {
            "handoff_id": handoff_id,
            "opportunity_id": "op_fixture",
            "research_id": "or_fixture",
            "outcome": "promotion_committed",
            "promotion": {
                "status": "promoted",
                "decision_code": "engineering_promotion_committed",
                "promotion_performed": True,
            },
            "outcome_memory": {
                "artifact": str(outcome_path),
                "artifact_sha256": hashlib.sha256(outcome_path.read_bytes()).hexdigest(),
            },
        }
        (handoff_dir / f"{handoff_id}.json").write_text(
            json.dumps(handoff_payload, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id=cycle_id, phase="promotion")
        journal.update(
            "outcome_memory",
            opportunity_id="op_fixture",
            evidence_id="oe_fixture",
            research_id="or_fixture",
            handoff_id=handoff_id,
        )

        first = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertEqual(first["status"], "recovered_terminal_cycle")
        self.assertEqual(first["action"], "recovered_terminal_outcome")
        recovered = json.loads(
            (self.root / "runtime/last_cycle.json").read_text(encoding="utf-8")
        )
        self.assertEqual(recovered["cycle_id"], cycle_id)
        self.assertEqual(recovered["outcome"], "promotion_committed")
        self.assertTrue(recovered["promotion_performed"])
        self.assertFalse(journal.path.exists())

        second = recover_interrupted_cycle(self.root, recovered_by_generation=6)
        self.assertEqual(second["status"], "nothing_to_recover")

    def test_finalization_fallback_preserves_known_terminal_outcome(self):
        from sira.runtime_reliability import persist_terminal_cycle

        result = {
            "kind": "self_improvement_cycle",
            "cycle_id": "sc_" + "e" * 32,
            "status": "completed",
            "outcome": "promotion_committed",
        }
        original = __import__("sira.runtime_reliability", fromlist=["write_json"]).write_json

        def fail_primary(path, payload):
            if Path(path).name == "last_cycle.json":
                raise OSError("injected primary persistence failure")
            return original(path, payload)

        with patch("sira.runtime_reliability.write_json", side_effect=fail_primary):
            report = persist_terminal_cycle(self.root, result)
        self.assertEqual(report["status"], "finalization_fallback_persisted")
        fallback = Path(report["artifact"])
        self.assertTrue(fallback.is_file())
        payload = json.loads(fallback.read_text(encoding="utf-8"))
        self.assertEqual(payload["logical_outcome"], "promotion_committed")

    def test_fallback_finalization_is_recovered_and_idempotent(self):
        from sira.runtime_reliability import (
            ActiveCycleJournal,
            persist_terminal_cycle,
            recover_interrupted_cycle,
        )

        cycle_id = "sc_" + "7" * 32
        result = {
            "kind": "self_improvement_cycle",
            "cycle_id": cycle_id,
            "status": "completed",
            "outcome": "promotion_committed",
            "opportunity_id": "op_fixture",
            "evidence_id": "oe_fixture",
            "research_id": "or_fixture",
            "handoff_id": "ohf_" + "8" * 32,
            "promotion": {
                "status": "promoted",
                "decision_code": "engineering_promotion_committed",
                "promotion_performed": True,
            },
        }
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id=cycle_id, phase="outcome_memory")
        journal.update(
            "outcome_memory",
            opportunity_id=result["opportunity_id"],
            evidence_id=result["evidence_id"],
            research_id=result["research_id"],
            handoff_id=result["handoff_id"],
        )
        original = __import__("sira.runtime_reliability", fromlist=["write_json"]).write_json

        def fail_primary(path, payload):
            if Path(path).name == "last_cycle.json":
                raise OSError("injected primary persistence failure")
            return original(path, payload)

        with patch("sira.runtime_reliability.write_json", side_effect=fail_primary):
            persist_terminal_cycle(self.root, result)
        first = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertEqual(first["status"], "recovered_terminal_cycle")
        recovered = json.loads((self.root / "runtime/last_cycle.json").read_text(encoding="utf-8"))
        self.assertEqual(recovered["outcome"], "promotion_committed")
        self.assertEqual(recovered["handoff_id"], result["handoff_id"])
        self.assertFalse((self.root / "runtime/active_cycle.json").exists())
        self.assertFalse((self.root / "runtime/reconciliation_required.json").exists())
        self.assertEqual(recover_interrupted_cycle(self.root, recovered_by_generation=6)["status"], "nothing_to_recover")

    def test_ambiguous_promotion_requires_reconciliation_and_blocks_loop(self):
        from sira.runtime import run_autonomous_loop
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle
        from sira.runtime import RuntimeStateStore

        RuntimeStateStore(self.root).save({
            "desired_state": "on",
            "worker_state": "starting",
            "pid": None,
            "generation": 4,
        })
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id="sc_" + "9" * 32, phase="promotion")
        report = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertEqual(report["status"], "reconciliation_required")
        self.assertTrue(journal.path.exists())
        calls = []
        result = run_autonomous_loop(
            self.root,
            4,
            cycle_interval=0,
            cycle_runner=lambda *_args, **_kwargs: calls.append(True),
        )
        self.assertEqual(result["status"], "reconciliation_required")
        self.assertEqual(calls, [])
        self.assertTrue((self.root / "runtime/reconciliation_required.json").is_file())

    def test_reconciliation_barrier_blocks_after_journal_is_removed(self):
        from sira.runtime import RuntimeStateStore, run_autonomous_loop
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        RuntimeStateStore(self.root).save({
            "desired_state": "on", "worker_state": "starting",
            "pid": None, "generation": 4,
        })
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id="sc_" + "a" * 32, phase="promotion")
        recover_interrupted_cycle(self.root, recovered_by_generation=5)
        journal.path.unlink()
        calls = []
        result = run_autonomous_loop(
            self.root, 4, cycle_interval=0,
            cycle_runner=lambda *_args, **_kwargs: calls.append(True),
        )
        self.assertEqual(result["status"], "reconciliation_required")
        self.assertEqual(calls, [])

    def test_reconciliation_barrier_blocks_in_fresh_python_process(self):
        from sira.runtime import RuntimeStateStore
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        RuntimeStateStore(self.root).save({
            "desired_state": "on", "worker_state": "starting",
            "pid": None, "generation": 4,
        })
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id="sc_" + "c" * 32, phase="promotion")
        recover_interrupted_cycle(self.root, recovered_by_generation=5)
        journal.path.unlink()
        code = (
            "import json, sys; "
            "from pathlib import Path; "
            "from sira.runtime import run_autonomous_loop; "
            "root = Path(sys.argv[1]); "
            "print(json.dumps(run_autonomous_loop(root, 4, cycle_interval=0, "
            "cycle_runner=lambda *a, **k: (_ for _ in ()).throw(AssertionError('ran')))))"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        completed = subprocess.run(
            [sys.executable, "-c", code, str(self.root)],
            env=env,
            cwd=ROOT / "tests",
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(json.loads(completed.stdout)["status"], "reconciliation_required")

    def test_barrier_symlink_and_directory_fail_closed(self):
        from sira.runtime_reliability import _read_reconciliation

        barrier = self.root / "runtime/reconciliation_required.json"
        barrier.parent.mkdir(parents=True, exist_ok=True)
        target = self.root / "outside.json"
        target.write_text("{}", encoding="utf-8")
        try:
            barrier.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        self.assertEqual(
            _read_reconciliation(self.root)["reason"],
            "reconciliation_barrier_invalid_file",
        )
        barrier.unlink()
        barrier.mkdir()
        self.assertEqual(
            _read_reconciliation(self.root)["reason"],
            "reconciliation_barrier_invalid_file",
        )

    def test_barrier_digest_mismatch_fails_closed(self):
        from sira.runtime_reliability import _read_reconciliation

        artifact = self.root / "runtime/recovery/rr_sc_digest.json"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("{}", encoding="utf-8")
        barrier = self.root / "runtime/reconciliation_required.json"
        barrier.write_text(json.dumps({
            "schema_version": 1,
            "kind": "autonomous_cycle_reconciliation",
            "status": "reconciliation_required",
            "cycle_id": "sc_" + "d" * 32,
            "recovery_artifact": str(artifact),
            "recovery_artifact_sha256": "0" * 64,
        }), encoding="utf-8")
        self.assertEqual(
            _read_reconciliation(self.root)["reason"],
            "reconciliation_barrier_evidence_digest_mismatch",
        )

    def test_malformed_matching_cycle_barrier_cannot_be_cleared(self):
        from sira.runtime_reliability import _clear_reconciliation

        barrier = self.root / "runtime/reconciliation_required.json"
        barrier.parent.mkdir(parents=True, exist_ok=True)
        barrier.write_text(json.dumps({
            "cycle_id": "sc_" + "f" * 32,
            "status": "reconciliation_required",
        }), encoding="utf-8")
        self.assertFalse(_clear_reconciliation(self.root, "sc_" + "f" * 32))
        self.assertTrue(barrier.exists())

    def test_barrier_wrong_schema_or_invalid_reference_cannot_be_cleared(self):
        from sira.runtime_reliability import _clear_reconciliation

        barrier = self.root / "runtime/reconciliation_required.json"
        barrier.parent.mkdir(parents=True, exist_ok=True)
        barrier.write_text(json.dumps({
            "schema_version": 99,
            "kind": "autonomous_cycle_reconciliation",
            "status": "reconciliation_required",
            "cycle_id": "sc_" + "e" * 32,
            "recovery_artifact": str(self.root / "outside.json"),
            "recovery_artifact_sha256": "0" * 64,
        }), encoding="utf-8")
        self.assertFalse(_clear_reconciliation(self.root, "sc_" + "e" * 32))
        self.assertTrue(barrier.exists())

    def test_barrier_symlink_or_nonregular_artifact_cannot_be_cleared(self):
        from sira.runtime_reliability import _clear_reconciliation

        recovery = self.root / "runtime/recovery"
        recovery.mkdir(parents=True, exist_ok=True)
        target = self.root / "outside.json"
        target.write_text("{}", encoding="utf-8")
        artifact = recovery / "artifact.json"
        try:
            artifact.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        barrier = self.root / "runtime/reconciliation_required.json"
        barrier.write_text(json.dumps({
            "schema_version": 1,
            "kind": "autonomous_cycle_reconciliation",
            "status": "reconciliation_required",
            "cycle_id": "sc_" + "d" * 32,
            "recovery_artifact": str(artifact),
            "recovery_artifact_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        }), encoding="utf-8")
        self.assertFalse(_clear_reconciliation(self.root, "sc_" + "d" * 32))
        self.assertTrue(barrier.exists())

    def test_existing_conflicting_barrier_is_preserved(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        cycle_id = "sc_" + "6" * 32
        recovery = self.root / "runtime/recovery"
        recovery.mkdir(parents=True, exist_ok=True)
        artifact = recovery / "other.json"
        artifact.write_text(json.dumps({"preserved": True}), encoding="utf-8")
        barrier = self.root / "runtime/reconciliation_required.json"
        barrier.write_text(json.dumps({
            "schema_version": 1,
            "kind": "autonomous_cycle_reconciliation",
            "status": "reconciliation_required",
            "cycle_id": "sc_" + "7" * 32,
            "recovery_artifact": str(artifact),
            "recovery_artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        }), encoding="utf-8")
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id=cycle_id, phase="promotion")
        with self.assertRaises(RuntimeError):
            recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertTrue(journal.path.exists())
        self.assertEqual(json.loads(barrier.read_text(encoding="utf-8"))["cycle_id"], "sc_" + "7" * 32)

    def test_identical_existing_barrier_retry_is_idempotent(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        cycle_id = "sc_" + "8" * 32
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id=cycle_id, phase="promotion")
        first = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        second = recover_interrupted_cycle(self.root, recovered_by_generation=6)
        self.assertEqual(first["artifact"], second["artifact"])
        self.assertEqual(second["status"], "reconciliation_required")
        self.assertTrue(journal.path.exists())

    def test_recovery_barrier_is_deterministic_and_reused(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        cycle_id = "sc_" + "b" * 32
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id=cycle_id, phase="promotion")
        first = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        second = recover_interrupted_cycle(self.root, recovered_by_generation=6)
        self.assertEqual(first["artifact"], second["artifact"])
        self.assertTrue(journal.path.exists())
        self.assertEqual(second["status"], "reconciliation_required")

    def test_invalid_fallback_does_not_remove_journal_or_claim_success(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        cycle_id = "sc_" + "a" * 32
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id=cycle_id, phase="promotion")
        fallback = self.root / "runtime/recovery" / f"finalization_{cycle_id}.json"
        fallback.parent.mkdir(parents=True, exist_ok=True)
        fallback.write_text("{not-json", encoding="utf-8")
        report = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertEqual(report["status"], "reconciliation_required")
        self.assertFalse((self.root / "runtime/last_cycle.json").exists())
        self.assertTrue(journal.path.exists())

    def test_conflicting_last_cycle_and_fallback_require_reconciliation(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        cycle_id = "sc_" + "b" * 32
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id=cycle_id, phase="promotion")
        journal_path = self.root / "runtime" / "active_cycle.json"
        journal_payload = json.loads(journal_path.read_text(encoding="utf-8"))
        journal_payload["handoff_id"] = "ohf_" + "c" * 32
        journal_path.write_text(json.dumps(journal_payload), encoding="utf-8")
        runtime_dir = self.root / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        (runtime_dir / "last_cycle.json").write_text(
            json.dumps({
                "cycle_id": cycle_id,
                "status": "completed",
                "outcome": "authorization_denied",
            }),
            encoding="utf-8",
        )
        fallback = runtime_dir / "recovery" / f"finalization_{cycle_id}.json"
        fallback.parent.mkdir(parents=True, exist_ok=True)
        fallback.write_text(
            json.dumps({
                "schema_version": 1,
                "kind": "autonomous_cycle_finalization_recovery",
                "cycle_id": cycle_id,
                "status": "finalization_fallback_persisted",
                "logical_status": "completed",
                "logical_outcome": "promotion_committed",
                "cycle": {
                    "cycle_id": cycle_id,
                    "status": "completed",
                    "outcome": "promotion_committed",
                    "promotion": {
                        "status": "promoted",
                        "decision_code": "engineering_promotion_committed",
                        "promotion_performed": True,
                    },
                },
            }),
            encoding="utf-8",
        )
        report = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertEqual(report["status"], "reconciliation_required")
        self.assertEqual(
            json.loads((runtime_dir / "last_cycle.json").read_text(encoding="utf-8"))["outcome"],
            "authorization_denied",
        )
        self.assertTrue(journal.path.exists())

    def test_finalization_fails_explicitly_if_primary_and_fallback_persistence_fail(self):
        from sira.runtime_reliability import persist_terminal_cycle

        result = {
            "cycle_id": "sc_" + "f" * 32,
            "status": "failed",
            "outcome": "cycle_error",
        }
        with patch(
            "sira.runtime_reliability.write_json",
            side_effect=OSError("injected persistence failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "terminal cycle persistence failed"):
                persist_terminal_cycle(self.root, result)

    def test_journal_cleanup_failure_leaves_journal_for_recovery(self):
        from sira.runtime_reliability import ActiveCycleJournal

        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id="sc_" + "1" * 32, phase="selection")
        with patch(
            "sira.runtime_reliability.os.unlink",
            side_effect=OSError("injected journal cleanup failure"),
        ):
            self.assertFalse(journal.finish(status="completed", outcome="done"))

    def test_recovery_metadata_failure_does_not_remove_journal(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id="sc_" + "2" * 32, phase="research")

        from sira import runtime_reliability
        original = runtime_reliability.write_json
        original_exclusive = runtime_reliability._write_json_exclusive_nofollow_at

        def fail_last_recovery(path, payload):
            if Path(path).name == "last_recovery.json":
                raise OSError("injected recovery metadata failure")
            return original(path, payload)

        with patch("sira.runtime_reliability.write_json", side_effect=fail_last_recovery):
            with self.assertRaises(OSError):
                recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertTrue(journal.path.exists())

    def test_barrier_without_cycle_ownership_remains_blocking(self):
        from sira.runtime_reliability import _read_reconciliation, recover_interrupted_cycle

        barrier = self.root / "runtime/reconciliation_required.json"
        barrier.parent.mkdir(parents=True, exist_ok=True)
        barrier.write_text("{not-json", encoding="utf-8")
        report = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertEqual(report["status"], "reconciliation_required")
        self.assertEqual(_read_reconciliation(self.root)["reason"], "reconciliation_barrier_corrupt")
        self.assertTrue(barrier.exists())

    def test_matching_terminal_evidence_clears_stale_barrier(self):
        from sira.runtime_reliability import recover_interrupted_cycle

        cycle_id = "sc_" + "3" * 32
        runtime_dir = self.root / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        (runtime_dir / "last_cycle.json").write_text(json.dumps({
            "cycle_id": cycle_id,
            "status": "completed",
            "outcome": "authorization_denied",
        }), encoding="utf-8")
        artifact = runtime_dir / "recovery" / "rr_stale.json"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        terminal = json.loads((runtime_dir / "last_cycle.json").read_text(encoding="utf-8"))
        recovery_record = {
            "schema_version": 1,
            "kind": "autonomous_cycle_recovery",
            "recovery_id": "rr_" + cycle_id.removeprefix("sc_"),
            "status": "recovered_terminal_cycle",
            "action": "recovered_terminal_outcome",
            "interrupted_cycle_id": cycle_id,
            "interrupted_phase": "outcome_memory",
            "cycle": terminal,
            "artifact": str(artifact),
        }
        artifact.write_text(json.dumps(recovery_record), encoding="utf-8")
        (runtime_dir / "reconciliation_required.json").write_text(json.dumps({
            "schema_version": 1,
            "kind": "autonomous_cycle_reconciliation",
            "status": "reconciliation_required",
            "cycle_id": cycle_id,
            "recovery_artifact": str(artifact),
            "recovery_artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        }), encoding="utf-8")
        (runtime_dir / "last_recovery.json").write_text(json.dumps({
            **recovery_record,
            "status": "recovered_terminal_cycle",
            "action": "recovered_terminal_outcome",
            "interrupted_cycle_id": cycle_id,
            "journal_cleanup": "completed",
        }), encoding="utf-8")
        report = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertEqual(report["status"], "recovered_terminal_cycle")
        self.assertFalse((runtime_dir / "reconciliation_required.json").exists())

    def test_barrier_write_failure_preserves_artifact_and_journal(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id="sc_" + "4" * 32, phase="promotion")
        original = __import__(
            "sira.runtime_reliability", fromlist=["_write_json_exclusive_nofollow_at"]
        )._write_json_exclusive_nofollow_at

        def fail_barrier(_dir_fd, name, _payload):
            if name == "reconciliation_required.json":
                raise OSError("injected barrier failure")
            return original(_dir_fd, name, _payload)

        with patch(
            "sira.runtime_reliability._write_json_exclusive_nofollow_at",
            side_effect=fail_barrier,
        ):
            with self.assertRaises(OSError):
                recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertTrue(journal.path.exists())
        self.assertTrue((self.root / "runtime/recovery").is_dir())

    def test_cleanup_pending_metadata_is_persisted_and_retry_completes(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        cycle_id = "sc_" + "5" * 32
        runtime_dir = self.root / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        (runtime_dir / "last_cycle.json").write_text(json.dumps({
            "cycle_id": cycle_id,
            "status": "completed",
            "outcome": "authorization_denied",
        }), encoding="utf-8")
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id=cycle_id, phase="outcome_memory")
        artifact = runtime_dir / "recovery" / (
            "rr_" + cycle_id.removeprefix("sc_") + ".json"
        )
        artifact.parent.mkdir(parents=True, exist_ok=True)
        terminal = json.loads((runtime_dir / "last_cycle.json").read_text(encoding="utf-8"))
        recovery_record = {
            "schema_version": 1,
            "kind": "autonomous_cycle_recovery",
            "recovery_id": "rr_" + cycle_id.removeprefix("sc_"),
            "status": "recovered_terminal_cycle",
            "action": "recovered_terminal_outcome",
            "interrupted_cycle_id": cycle_id,
            "interrupted_phase": "outcome_memory",
            "cycle": terminal,
            "artifact": str(artifact),
        }
        artifact.write_text(json.dumps(recovery_record), encoding="utf-8")
        (runtime_dir / "reconciliation_required.json").write_text(json.dumps({
            "schema_version": 1,
            "kind": "autonomous_cycle_reconciliation",
            "status": "reconciliation_required",
            "cycle_id": cycle_id,
            "recovery_artifact": str(artifact),
            "recovery_artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        }), encoding="utf-8")
        recovery_record["journal_cleanup"] = "completed"
        (runtime_dir / "last_recovery.json").write_text(
            json.dumps(recovery_record), encoding="utf-8"
        )
        with patch("sira.runtime_reliability._clear_reconciliation", return_value=False):
            first = recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertEqual(first["recovery_state"], "barrier_cleanup_pending")
        persisted = json.loads((runtime_dir / "last_recovery.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["barrier_cleanup"], "pending")
        second = recover_interrupted_cycle(self.root, recovered_by_generation=6)
        self.assertEqual(second["recovery_state"], "recovery_complete")
        self.assertFalse((runtime_dir / "reconciliation_required.json").exists())

    def test_completion_metadata_failure_restores_barrier_after_journal_cleanup(self):
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        cycle_id = "sc_" + "9" * 32
        runtime_dir = self.root / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        terminal = {
            "cycle_id": cycle_id,
            "status": "completed",
            "outcome": "authorization_denied",
        }
        (runtime_dir / "last_cycle.json").write_text(
            json.dumps(terminal), encoding="utf-8"
        )
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id=cycle_id, phase="outcome_memory")
        artifact = runtime_dir / "recovery" / f"rr_{cycle_id.removeprefix('sc_')}.json"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        recovery_record = {
            "schema_version": 1,
            "kind": "autonomous_cycle_recovery",
            "recovery_id": f"rr_{cycle_id.removeprefix('sc_')}",
            "status": "recovered_terminal_cycle",
            "action": "recovered_terminal_outcome",
            "interrupted_cycle_id": cycle_id,
            "interrupted_phase": "outcome_memory",
            "cycle": terminal,
            "artifact": str(artifact),
        }
        artifact.write_text(json.dumps(recovery_record), encoding="utf-8")
        barrier = {
            "schema_version": 1,
            "kind": "autonomous_cycle_reconciliation",
            "status": "reconciliation_required",
            "cycle_id": cycle_id,
            "recovery_artifact": str(artifact),
            "recovery_artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        }
        (runtime_dir / "reconciliation_required.json").write_text(
            json.dumps(barrier), encoding="utf-8"
        )

        from sira import runtime_reliability
        original = runtime_reliability.write_json
        original_exclusive = runtime_reliability._write_json_exclusive_nofollow_at
        writes = {"last_recovery": 0}

        def fail_final_completion(path, payload):
            if Path(path).name == "last_recovery.json":
                writes["last_recovery"] += 1
                if writes["last_recovery"] == 3:
                    raise OSError("injected completion metadata failure")
            return original(path, payload)

        with patch("sira.runtime_reliability.write_json", side_effect=fail_final_completion):
            with self.assertRaises(OSError):
                recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertFalse(journal.path.exists())
        self.assertTrue((runtime_dir / "reconciliation_required.json").exists())
        persisted = json.loads((runtime_dir / "last_recovery.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["recovery_state"], "barrier_cleanup_pending")

    def test_failed_restoration_leaves_durable_intent_and_blocks_restart(self):
        from sira.runtime import RuntimeStateStore, run_autonomous_loop
        from sira.runtime_reliability import ActiveCycleJournal, recover_interrupted_cycle

        cycle_id = "sc_" + "a" * 32
        runtime_dir = self.root / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        terminal = {
            "cycle_id": cycle_id,
            "status": "completed",
            "outcome": "authorization_denied",
        }
        (runtime_dir / "last_cycle.json").write_text(json.dumps(terminal), encoding="utf-8")
        journal = ActiveCycleJournal(self.root)
        journal.start(generation=4, cycle_id=cycle_id, phase="outcome_memory")
        artifact = runtime_dir / "recovery" / f"rr_{cycle_id.removeprefix('sc_')}.json"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        recovery_record = {
            "schema_version": 1,
            "kind": "autonomous_cycle_recovery",
            "recovery_id": f"rr_{cycle_id.removeprefix('sc_')}",
            "status": "recovered_terminal_cycle",
            "action": "recovered_terminal_outcome",
            "interrupted_cycle_id": cycle_id,
            "interrupted_phase": "outcome_memory",
            "cycle": terminal,
            "artifact": str(artifact),
        }
        artifact.write_text(json.dumps(recovery_record), encoding="utf-8")
        (runtime_dir / "reconciliation_required.json").write_text(json.dumps({
            "schema_version": 1,
            "kind": "autonomous_cycle_reconciliation",
            "status": "reconciliation_required",
            "cycle_id": cycle_id,
            "recovery_artifact": str(artifact),
            "recovery_artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        }), encoding="utf-8")

        from sira import runtime_reliability
        original = runtime_reliability.write_json
        original_exclusive = runtime_reliability._write_json_exclusive_nofollow_at
        writes = {"last_recovery": 0}

        def fail_completion(path, payload):
            if Path(path).name == "last_recovery.json":
                writes["last_recovery"] += 1
                if writes["last_recovery"] >= 3:
                    raise OSError("injected completion persistence failure")
            return original(path, payload)

        def fail_restore(_dir_fd, name, _payload):
            if name == "reconciliation_required.json" and writes["last_recovery"] >= 3:
                raise OSError("injected barrier restoration failure")
            return original_exclusive(_dir_fd, name, _payload)

        with patch("sira.runtime_reliability.write_json", side_effect=fail_completion):
            with patch(
                "sira.runtime_reliability._write_json_exclusive_nofollow_at",
                side_effect=fail_restore,
            ):
                with self.assertRaises(OSError):
                    recover_interrupted_cycle(self.root, recovered_by_generation=5)
        self.assertFalse(journal.path.exists())
        self.assertFalse((runtime_dir / "reconciliation_required.json").exists())
        intent = runtime_dir / "recovery/reconciliation_intent.json"
        self.assertTrue(intent.is_file())

        restarted = recover_interrupted_cycle(self.root, recovered_by_generation=6)
        self.assertEqual(restarted["status"], "reconciliation_required")
        RuntimeStateStore(self.root).save({
            "desired_state": "on",
            "worker_state": "starting",
            "pid": None,
            "generation": 6,
        })
        result = run_autonomous_loop(
            self.root,
            6,
            cycle_interval=0,
            cycle_runner=lambda *_args, **_kwargs: self.fail("cycle executed"),
        )
        self.assertEqual(result["status"], "reconciliation_required")


class ReliabilityCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()


    def test_cli_exposes_reliability_check(self):
        from sira.cli import main

        fake = {
            "status": "passed",
            "checks": {"recovery": True},
            "api_requests": 0,
            "metered_model_requests": 0,
            "paid_spending": False,
        }
        out = io.StringIO()
        with patch("sira.cli.run_reliability_check", return_value=fake):
            with redirect_stdout(out):
                rc = main(["--root", str(self.root), "self", "reliability-check"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "passed")

    def test_reliability_check_is_local_only(self):
        from sira.runtime_reliability import run_reliability_check

        report = run_reliability_check(self.root)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["api_requests"], 0)
        self.assertEqual(report["metered_model_requests"], 0)
        self.assertFalse(report["paid_spending"])
        self.assertTrue(all(report["checks"].values()))


if __name__ == "__main__":
    unittest.main()
