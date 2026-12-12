"""Failure injection and recovery for an in-memory synthetic fixture only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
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
