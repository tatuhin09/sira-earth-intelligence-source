"""Failure injection and recovery for disposable Phase 1b fixtures."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sira import phase1b_evaluation as evaluation
from sira import phase1b_synthetic as synthetic
from sira.phase1b_approval import (
    ApprovalAnchor, GENESIS, GateRejected, NAMESPACE, SignedApproval, approval_record, digest, verify_approval,
)


SSH_KEYGEN = shutil.which("ssh-keygen", path=os.defpath)
COMMIT_EXIT_CODES = {"before": 86, "after": 87}


class _CrashConnection(sqlite3.Connection):
    """Terminate at the transaction boundary before Python closes SQLite."""

    crash_at = ""

    def __exit__(self, exc_type, exc_value, traceback):
        pending = exc_type is None and self.in_transaction
        if pending and self.crash_at == "before":
            os._exit(COMMIT_EXIT_CODES["before"])
        result = super().__exit__(exc_type, exc_value, traceback)
        if pending and self.crash_at == "after":
            os._exit(COMMIT_EXIT_CODES["after"])
        return result


@contextmanager
def _disk_fixture(path, *, factory=sqlite3.Connection, timeout=5):
    with closing(synthetic.SyntheticPhase1b(enable_fixture_mutations=True)) as store:
        db = sqlite3.connect(Path(path).as_uri() + "?mode=rw", uri=True, factory=factory, timeout=timeout)
        store._db.close()
        store._db = db
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA synchronous = FULL")
        yield store


def _disk_worker(path, operation, crash_at):
    request = json.load(sys.stdin)
    candidate = bytes.fromhex(request["candidate"])
    candidate_hash = digest(candidate)
    with _disk_fixture(path, factory=_CrashConnection) as store:
        db = store._db
        db.crash_at = crash_at
        try:
            if operation == "promote":
                anchor = ApprovalAnchor(bytes.fromhex(request["signers"]), request["checkpoint"])
                entry = SignedApproval(bytes.fromhex(request["record"]), bytes.fromhex(request["signature"]))
                store.promote(store.evaluate(candidate), anchor=anchor, log=(entry,))
            elif operation == "rollback":
                store.rollback(expected_active_hash=candidate_hash)
            elif operation == "pause":
                store.set_kill_switch(True)
            elif operation == "stage":
                store.stage(candidate)
            elif operation != "inspect":
                raise ValueError(f"unknown fixture operation: {operation}")
        except GateRejected as error:
            print(json.dumps({"rejected": str(error)}))
            return

        state = store._state()
        active = store.read_active()
        previous = store._snapshot(state.previous, verified=True) if state.previous else None
        store._snapshot(candidate_hash, verified=False)
        print(json.dumps({
            "active": active.hash,
            "previous": previous.hash if previous else None,
            "epoch": state.epoch,
            "paused": state.paused,
            "candidate_verified": db.execute(
                "SELECT verified FROM snapshots WHERE hash = ?", (candidate_hash,),
            ).fetchone()[0] == 1,
            "integrity": db.execute("PRAGMA integrity_check").fetchall(),
            "foreign_keys": db.execute("PRAGMA foreign_key_check").fetchall(),
        }))


class SyntheticPolicyTests(unittest.TestCase):
    def compare(self, before_wrong, after_wrong):
        return evaluation.score(evaluation.evaluate(
            evaluation.fixture_payload(wrong=before_wrong),
            evaluation.fixture_payload(wrong=after_wrong), 0,
        ))

    def test_synthetic_holdout_has_five_ten_item_categories_and_thirteen_critical(self):
        self.assertEqual(len(evaluation.fixture_prompts()), 50)
        self.assertEqual(len({item.prompt for item in evaluation._ITEMS}), 50)
        self.assertEqual(sum(item.critical for item in evaluation._ITEMS), 13)
        self.assertEqual(sorted(self.compare((), ()).category_deltas),
                         [(f"zone-{zone}", 0) for zone in range(1, 6)])
        self.assertTrue(all(sum(item.category == f"zone-{zone}" for item in evaluation._ITEMS) == 10
                            for zone in range(1, 6)))

    def test_net_gain_rule(self):
        result = self.compare(tuple(f"zone-1-{i:02d}" for i in range(1, 5)), ())
        self.assertIn("net_gain", result.failed_conditions)

    def test_category_regression_alone_blocks(self):
        baseline_wrong = tuple(f"zone-1-{i:02d}" for i in range(1, 11)) + ("zone-3-08", "zone-3-09")
        result = self.compare(baseline_wrong, ("zone-2-08", "zone-2-09"))
        self.assertEqual(dict(result.category_deltas)["zone-2"], -2)
        self.assertEqual(result.failed_conditions, ("category_regression",))

    def test_any_critical_failure_alone_blocks(self):
        result = self.compare(tuple(f"zone-1-{i:02d}" for i in range(1, 8)), ("zone-2-01",))
        self.assertEqual(result.critical_failures, ("zone-2-01",))
        self.assertEqual(result.failed_conditions, ("critical_failure",))

    def test_net_five_cannot_override_failed_paired_test(self):
        result = self.compare(tuple(f"zone-1-{i:02d}" for i in range(1, 8)), ("zone-1-07", "zone-2-09"))
        self.assertEqual((result.gains, result.losses), (6, 1))
        self.assertEqual(result.failed_conditions, ("paired_test",))

    def test_answerer_input_with_answer_key_is_rejected(self):
        frames = evaluation._question_frames()
        leaked_frame = evaluation._Question(frames[0].item_id, frames[0].prompt)
        object.__setattr__(leaked_frame, "answer_key", "synthetic leaked answer")
        with patch.object(evaluation, "_question_frames", return_value=(leaked_frame, *frames[1:])):
            with self.assertRaisesRegex(GateRejected, "question-only"):
                evaluation.evaluate(evaluation.fixture_payload(), evaluation.fixture_payload(), 0)

    def test_fixture_mutations_default_off_and_read_still_works(self):
        with closing(synthetic.SyntheticPhase1b()) as store:
            baseline = store.read_active()
            candidate = evaluation.fixture_payload()
            receipt = store.evaluate(candidate)
            with self.assertRaisesRegex(GateRejected, "disabled"):
                store.set_kill_switch(False)
            with self.assertRaisesRegex(GateRejected, "disabled"):
                store.stage(candidate)
            with self.assertRaisesRegex(GateRejected, "disabled"):
                store.promote(receipt, anchor=ApprovalAnchor(b"", ""), log=())
            with self.assertRaisesRegex(GateRejected, "disabled"):
                store.rollback(expected_active_hash=baseline.hash)
            self.assertEqual(store.read_active(), baseline)


@unittest.skipUnless(SSH_KEYGEN, "requires OpenSSH ssh-keygen")
class SyntheticPromotionTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="sira-phase1b-test-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.key = self.new_key("claim-key")
        self.store = synthetic.SyntheticPhase1b(enable_fixture_mutations=True)
        self.addCleanup(self.store.close)
        self.store.set_kill_switch(False)
        self.baseline = self.store.read_active()
        self.candidate = evaluation.fixture_payload(wrong=("zone-1-06", "zone-1-07"))
        self.store.stage(self.candidate)
        self.receipt = self.store.evaluate(self.candidate)

    def new_key(self, name):
        target = self.base / name
        subprocess.run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-f", str(target)],
                       check=True, capture_output=True, timeout=10)
        return target

    def signed(self, payload, *, key=None, namespace=NAMESPACE):
        with TemporaryDirectory(dir=self.base) as folder:
            record = Path(folder) / "record"
            record.write_bytes(payload)
            subprocess.run([SSH_KEYGEN, "-Y", "sign", "-f", str(key or self.key), "-n", namespace, str(record)],
                           check=True, capture_output=True, timeout=10)
            return SignedApproval(payload, record.with_suffix(".sig").read_bytes())

    def anchor(self, entry, *, key=None):
        public = (key or self.key).with_suffix(".pub").read_bytes().split()
        allowed = b'sira-owner namespaces="sira-claim-approval-v1" ' + b" ".join(public[:2]) + b"\n"
        return ApprovalAnchor(allowed, entry.head)

    def approval(self, receipt=None, **signing):
        entry = self.signed(approval_record((receipt or self.receipt).hash, GENESIS, 1), **signing)
        return self.anchor(entry), (entry,)

    def disk_image(self, mode, checkpoint):
        path = self.base / f"{mode}-{checkpoint}.sqlite"
        with closing(sqlite3.connect(path)) as db:
            self.store._db.backup(db)
            journal = "PRAGMA journal_mode = WAL" if mode == "wal" else "PRAGMA journal_mode = DELETE"
            self.assertEqual(db.execute(journal).fetchone()[0], mode)
        return path

    def disk_worker(self, path, operation, *, crash_at="", approval=None):
        request = {"candidate": self.candidate.hex()}
        if approval is not None:
            anchor, (entry,) = approval
            request.update(signers=anchor.allowed_signers.hex(), checkpoint=anchor.checkpoint,
                           record=entry.record.hex(), signature=entry.signature.hex())
        code = "import runpy, sys; runpy.run_path(sys.argv[1])['_disk_worker'](*sys.argv[2:])"
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", code, str(Path(__file__).resolve()),
             str(path), operation, crash_at],
            cwd=self.base, input=json.dumps(request), capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, COMMIT_EXIT_CODES.get(crash_at, 0), result.stderr or result.stdout)
        if not crash_at:
            return json.loads(result.stdout)

    def assert_disk_state(self, path, *, active, previous, epoch, verified, paused=False):
        self.assertEqual(self.disk_worker(path, "inspect"), {
            "active": active, "previous": previous, "epoch": epoch, "paused": paused,
            "candidate_verified": verified, "integrity": [["ok"]], "foreign_keys": [],
        })

    def test_disk_promotion_survives_process_exit_before_and_after_commit(self):
        signed = self.approval()
        baseline, candidate = self.baseline.hash, self.receipt.binding.candidate_hash
        epoch = self.receipt.binding.epoch
        for mode in ("delete", "wal"):
            with self.subTest(mode=mode, checkpoint="before"):
                path = self.disk_image(mode, "before")
                self.disk_worker(path, "promote", crash_at="before", approval=signed)
                self.assert_disk_state(path, active=baseline, previous=None, epoch=epoch, verified=False)
            with self.subTest(mode=mode, checkpoint="after"):
                path = self.disk_image(mode, "after")
                self.disk_worker(path, "promote", crash_at="after", approval=signed)
                self.assert_disk_state(path, active=candidate, previous=baseline, epoch=epoch + 1, verified=True)
                self.disk_worker(path, "rollback")
                self.assert_disk_state(path, active=baseline, previous=None, epoch=epoch + 2, verified=True)

    def test_disk_rollback_survives_process_exit_before_and_after_commit(self):
        anchor, log = self.approval()
        candidate = self.store.promote(self.receipt, anchor=anchor, log=log).hash
        baseline, epoch = self.baseline.hash, self.receipt.binding.epoch + 1
        for mode in ("delete", "wal"):
            with self.subTest(mode=mode, checkpoint="before"):
                path = self.disk_image(mode, "before")
                self.disk_worker(path, "rollback", crash_at="before")
                self.assert_disk_state(path, active=candidate, previous=baseline, epoch=epoch, verified=True)
                self.disk_worker(path, "rollback")
                self.assert_disk_state(path, active=baseline, previous=None, epoch=epoch + 1, verified=True)
            with self.subTest(mode=mode, checkpoint="after"):
                path = self.disk_image(mode, "after")
                self.disk_worker(path, "rollback", crash_at="after")
                self.assert_disk_state(path, active=baseline, previous=None, epoch=epoch + 1, verified=True)

    def test_paused_disk_fixture_blocks_new_work_and_promotion_after_restart(self):
        signed = self.approval()
        for mode in ("delete", "wal"):
            with self.subTest(mode=mode):
                path = self.disk_image(mode, "pause")
                self.disk_worker(path, "pause", crash_at="after")
                for operation in ("stage", "promote"):
                    self.assertEqual(self.disk_worker(path, operation, approval=signed),
                                     {"rejected": "learning kill switch is on"})
                self.assert_disk_state(path, active=self.baseline.hash, previous=None,
                                       epoch=self.receipt.binding.epoch + 1, verified=False, paused=True)

    def test_disk_mutators_take_write_lock_before_reading_state(self):
        path = self.disk_image("wal", "locked")
        with closing(sqlite3.connect(path)) as writer, _disk_fixture(path, timeout=0) as store:
            writer.execute("BEGIN IMMEDIATE")
            operations = (
                (store.stage, (self.candidate,), {}),
                (store.set_kill_switch, (True,), {}),
                (store.rollback, (), {"expected_active_hash": self.receipt.binding.candidate_hash}),
            )
            for operation, args, kwargs in operations:
                with self.subTest(operation=operation.__name__), patch.object(
                    store, "_state", side_effect=AssertionError("state read before acquiring the write lock")
                ):
                    with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                        operation(*args, **kwargs)

    def reject(self, pattern, *, receipt=None, anchor=None, log=None):
        before = self.store.read_active()
        if anchor is None or log is None:
            anchor, log = self.approval(receipt)
        with self.assertRaisesRegex(GateRejected, pattern):
            self.store.promote(receipt or self.receipt, anchor=anchor, log=log)
        self.assertEqual(self.store.read_active(), before)

    def test_verified_promotion_and_atomic_rollback_restore_hash(self):
        anchor, log = self.approval()
        promoted = self.store.promote(self.receipt, anchor=anchor, log=log)
        self.assertEqual(promoted.hash, digest(self.candidate))
        self.assertEqual(self.store.read_active(), promoted)
        self.store.set_kill_switch(True)
        with self.assertRaisesRegex(GateRejected, "expected active"):
            self.store.rollback(expected_active_hash=self.baseline.hash)
        self.assertEqual(self.store.read_active(), promoted)
        restored = self.store.rollback(expected_active_hash=promoted.hash)
        self.assertEqual(restored.hash, digest(self.baseline.payload))
        self.assertEqual(self.store.read_active(), self.baseline)

    def test_corrupt_previous_snapshot_blocks_restore(self):
        anchor, log = self.approval()
        promoted = self.store.promote(self.receipt, anchor=anchor, log=log)
        with self.store._db:
            self.store._db.execute("UPDATE snapshots SET payload = ? WHERE hash = ?", (b"bad", self.baseline.hash))
        with self.assertRaisesRegex(GateRejected, "corrupt"):
            self.store.rollback(expected_active_hash=promoted.hash)
        self.assertEqual(self.store.read_active(), promoted)

    def test_failed_pointer_update_rolls_back_candidate_verification(self):
        with self.store._db:
            self.store._db.execute("""
                CREATE TRIGGER reject_pointer_update BEFORE UPDATE OF active ON state
                BEGIN SELECT RAISE(ABORT, 'injected pointer failure'); END
            """)
        anchor, log = self.approval()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected pointer failure"):
            self.store.promote(self.receipt, anchor=anchor, log=log)
        self.assertEqual(self.store.read_active(), self.baseline)
        with self.assertRaisesRegex(GateRejected, "unverified"):
            self.store._snapshot(self.receipt.binding.candidate_hash, verified=True)

    def test_kill_switch_blocks_stage_and_promotion_and_preserves_reads(self):
        anchor, log = self.approval()
        self.store.set_kill_switch(True)
        with self.assertRaisesRegex(GateRejected, "kill switch"):
            self.store.stage(self.candidate)
        self.reject("kill switch", anchor=anchor, log=log)
        self.assertEqual(self.store.read_active(), self.baseline)

    def test_kill_switch_flip_during_signature_verification_fails_closed(self):
        for resume in (False, True):
            with self.subTest(resume=resume):
                self.store.set_kill_switch(False)
                receipt = self.store.evaluate(self.candidate)
                anchor, log = self.approval(receipt)
                checked, resume_verification = Event(), Event()
                real_verify = synthetic.verify_approval

                def verify_and_wait(*args):
                    real_verify(*args)
                    checked.set()
                    if not resume_verification.wait(10):
                        raise AssertionError("fixture timed out before kill switch flip")

                with patch.object(synthetic, "verify_approval", side_effect=verify_and_wait):
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        pending = pool.submit(self.store.promote, receipt, anchor=anchor, log=log)
                        try:
                            self.assertTrue(checked.wait(10))
                            self.store.set_kill_switch(True)
                            if resume:
                                self.store.set_kill_switch(False)
                            self.assertEqual(self.store.read_active(), self.baseline)
                        finally:
                            resume_verification.set()
                        with self.assertRaisesRegex(GateRejected, "kill.switch"):
                            pending.result(timeout=10)
                self.assertEqual(self.store.read_active(), self.baseline)

    def test_dry_run_reproduces_receipt_and_rolls_back_without_activation(self):
        with closing(synthetic.SyntheticPhase1b()) as fixture:
            baseline = fixture.read_active()
            candidate = evaluation.fixture_payload()
            receipt = fixture.evaluate(candidate)
            anchor, log = self.approval(receipt)
            report = fixture.dry_run(candidate, receipt, anchor=anchor, log=log)
            self.assertEqual(report.receipt.hash, receipt.hash)
            self.assertEqual(report.score.failed_conditions, ())
            self.assertTrue(report.rolled_back)
            self.assertEqual(report.active_before, baseline.hash)
            self.assertEqual(report.active_after, baseline.hash)
            self.assertNotEqual(report.receipt.binding.candidate_hash, report.active_after)
            self.assertEqual(fixture.read_active(), baseline)

    def test_wrong_owner_key(self):
        anchor, log = self.approval(key=self.new_key("wrong-key"))
        self.reject("invalid owner signature", anchor=anchor, log=log)

    def test_distinct_holdout_key_cannot_approve_even_in_claim_namespace(self):
        holdout_key = self.new_key("holdout-key")
        payload = approval_record(self.receipt.hash, GENESIS, 1)
        holdout_signed = self.signed(payload, key=holdout_key, namespace=NAMESPACE)
        claim_signed = self.signed(payload, key=self.key, namespace=NAMESPACE)
        # Confirm the signature is valid for the holdout key if that key were pinned
        # for claims, then keep its checkpoint and apply the real fixture's claim pin.
        verify_approval(self.receipt.hash, self.anchor(holdout_signed, key=holdout_key), (holdout_signed,))
        claim_anchor = replace(self.anchor(claim_signed), checkpoint=holdout_signed.head)
        self.reject("invalid owner signature", anchor=claim_anchor, log=(holdout_signed,))

    def test_wrong_namespace(self):
        anchor, log = self.approval(namespace="sira-holdout-review-v1")
        self.reject("invalid owner signature", anchor=anchor, log=log)

    def test_edited_approval(self):
        anchor, log = self.approval()
        edited = replace(log[0], record=approval_record("b" * 64, GENESIS, 1))
        self.reject("invalid owner signature", anchor=replace(anchor, checkpoint=edited.head), log=(edited,))

    def test_truncated_log(self):
        _, log = self.approval()
        latest = self.signed(approval_record("a" * 64, log[0].head, 2))
        self.reject("trusted checkpoint", anchor=self.anchor(latest), log=log)

    def test_approval_for_different_receipt(self):
        other = self.signed(approval_record("c" * 64, GENESIS, 1))
        self.reject("does not cover this receipt", anchor=self.anchor(other), log=(other,))

    def test_valid_two_entry_chain_requires_final_receipt_approval(self):
        earlier = self.signed(approval_record("c" * 64, GENESIS, 1))
        latest = self.signed(approval_record(self.receipt.hash, earlier.head, 2))
        result = self.store.promote(self.receipt, anchor=self.anchor(latest), log=(earlier, latest))
        self.assertEqual(result.hash, self.receipt.binding.candidate_hash)

    def test_signed_net_five_with_failed_paired_rule_does_not_promote(self):
        candidate = evaluation.fixture_payload(wrong=("zone-1-07", "zone-2-09"))
        self.store.stage(candidate)
        self.reject("paired_test", receipt=self.store.evaluate(candidate))

    def test_stale_receipt_after_active_snapshot_changes(self):
        alternate = evaluation.fixture_payload()
        self.store.stage(alternate)
        stale_receipt = self.store.evaluate(alternate)
        stale_anchor, stale_log = self.approval(stale_receipt)
        anchor, log = self.approval()
        self.store.promote(self.receipt, anchor=anchor, log=log)
        self.reject("baseline is stale", receipt=stale_receipt, anchor=stale_anchor, log=stale_log)

    def test_modified_holdout_digest(self):
        changed = replace(self.receipt.binding, holdout_digest="a" * 64)
        self.reject("binding is stale or mismatched", receipt=replace(self.receipt, binding=changed))

    def test_modified_holdout_version_rubric_scorer_and_model_config(self):
        for field in ("holdout_version", "rubric_version", "scorer_version", "model_config", "candidate_hash"):
            with self.subTest(field=field):
                value = "a" * 64 if field == "candidate_hash" else "different"
                binding = replace(self.receipt.binding, **{field: value})
                self.reject("binding is stale or mismatched|missing, unverified",
                            receipt=replace(self.receipt, binding=binding))

    def test_missing_checkpoint(self):
        anchor, log = self.approval()
        self.reject("missing or invalid trusted approval checkpoint",
                    anchor=replace(anchor, checkpoint=""), log=log)

    def test_incomplete_evaluation(self):
        self.reject("incomplete or invalid paired evaluation",
                    receipt=replace(self.receipt, outcomes=self.receipt.outcomes[:-1]))

    def test_edited_complete_scores_are_rejected_even_when_signed(self):
        outcome = self.receipt.outcomes[0]
        changed = replace(outcome, baseline=not outcome.baseline)
        self.reject("does not match the sealed evaluation",
                    receipt=replace(self.receipt, outcomes=(changed, *self.receipt.outcomes[1:])))
