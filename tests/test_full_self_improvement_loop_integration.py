import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sira.code_writer import CodeModelBatch
from sira.engineering_runtime import _finish, run_engineering_runtime_handoff
from sira.engineering_writer import EngineeringResearchBackedWriter
from sira.memory import MemoryStore


class _OfflinePatchModel:
    name = "offline-fixture"
    model_id = "offline-fixture-v1"

    def __init__(self, content: str):
        self.content = content

    def generate_patch(self, _payload, _schema):
        return CodeModelBatch({
            "summary": "Make the bounded fixture improvement.",
            "edits": [{
                "path": "src/sira/example.py",
                "content": self.content,
                "reason": "Deterministic offline integration fixture.",
            }],
        })


def _passed_command(_argv, **_kwargs):
    return {
        "status": "passed",
        "returncode": 0,
        "timed_out": False,
        "output_limit_exceeded": False,
        "output_bytes": 0,
        "output_sha256": hashlib.sha256(b"").hexdigest(),
        "duration_ms": 1,
        "_diagnostic_text": "",
    }


class FullSelfImprovementLoopIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        source = self.root / "src/sira/example.py"
        source.parent.mkdir(parents=True)
        source.write_text(
            "def value(number):\n"
            "    return number + 1\n",
            encoding="utf-8",
        )
        (self.root / "tests").mkdir()
        (self.root / "tests/test_example.py").write_text(
            "from src.sira.example import value\n\n"
            "def test_value():\n"
            "    assert value(1) == 2\n",
            encoding="utf-8",
        )
        self.target = {
            "target_kind": "opportunity",
            "opportunity_id": "op_" + "1" * 32,
            "path": "src/sira/example.py",
            "symbol": "value",
        }
        self.evidence = {
            "evidence_id": "oe_" + "2" * 32,
            "assessment": {"decision": "research_ready"},
            "opportunity": {
                **self.target,
                "fingerprint": "3" * 64,
                "type": "complex_function",
                "summary": "A deterministic fixture opportunity.",
            },
            "success_criteria": {
                "unit_tests_must_pass": True,
                "test_count_must_not_decrease": True,
                "protected_shell_must_remain_unchanged": True,
            },
        }
        self.research = {
            "research_id": "or_" + "4" * 32,
            "writer_handoff_allowed": True,
            "research_quality": {"decision": "writer_ready"},
            "paid_spending": False,
            "metered_model_requests": 0,
            "candidate_strategies": [{"strategy": "Bounded local refactor."}],
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _writer_factory(self, _root):
        return EngineeringResearchBackedWriter(
            self.root,
            _OfflinePatchModel(
                "def value(number):\n"
                "    result = number + 1\n"
                "    return result\n"
            ),
        )

    def test_real_engineering_chain_records_measured_success(self):
        report = run_engineering_runtime_handoff(
            self.root,
            self.target,
            self.evidence,
            self.research,
            worker_task_id="fixture-worker",
            writer_factory=self._writer_factory,
            command_runner=_passed_command,
            state_root=self.root.parent / "external-state",
        )

        self.assertEqual(report["status"], "promoted")
        self.assertTrue(report["promotion_performed"])
        self.assertEqual(report["outcome"], "promotion_committed")
        self.assertEqual(
            report["outcome_memory"]["origin"], "promotion_outcome"
        )
        memory = MemoryStore(self.root).show(report["outcome_memory"]["memory_id"])
        self.assertEqual(memory["status"], "validated")
        self.assertEqual(memory["origin_kind"], "promotion_outcome")
        self.assertEqual(memory["occurrences"][0]["details"]["outcome"], "promotion_committed")
        self.assertTrue((self.root / "src/sira/example.py").read_text().find("result") >= 0)

    def test_authorization_denial_records_non_success_outcome_without_promotion(self):
        calls = []

        def deny(_root, _attempt, _evaluation):
            return {
                "decision": "deny",
                "decision_code": "fixture_authorization_denied",
                "promotion_allowed": False,
                "authority_scope": "none",
                "authorization": None,
            }

        def promoter(*_args, **_kwargs):
            calls.append(True)
            raise AssertionError("promotion must not run after denial")

        report = run_engineering_runtime_handoff(
            self.root,
            self.target,
            self.evidence,
            self.research,
            worker_task_id="fixture-denied",
            writer_factory=self._writer_factory,
            authorizer=deny,
            promoter=promoter,
            command_runner=_passed_command,
            state_root=self.root.parent / "external-state-denied",
        )

        self.assertEqual(report["status"], "denied")
        self.assertFalse(report["promotion_performed"])
        self.assertEqual(calls, [])
        memory = MemoryStore(self.root).show(report["outcome_memory"]["memory_id"])
        self.assertNotEqual(memory["status"], "validated")
        self.assertEqual(memory["origin_kind"], "rejection_outcome")
        self.assertEqual(
            memory["occurrences"][0]["details"]["outcome"], "fixture_authorization_denied"
        )

    def test_stop_boundary_prevents_promotion_and_records_unknown_outcome(self):
        report = run_engineering_runtime_handoff(
            self.root,
            self.target,
            self.evidence,
            self.research,
            worker_task_id="fixture-stop",
            runtime_guard=lambda: False,
            writer_factory=self._writer_factory,
            command_runner=_passed_command,
            state_root=self.root.parent / "external-state-stop",
        )

        self.assertEqual(report["status"], "stopped_by_request")
        self.assertFalse(report["promotion_performed"])
        self.assertEqual(report["outcome_memory"]["status"], "observed")
        self.assertTrue(Path(report["outcome_memory"]["artifact"]).is_file())

    def test_post_promotion_verification_failure_rolls_back_and_records_failure(self):
        calls = 0

        def fail_after_candidate_verification(_argv, **_kwargs):
            nonlocal calls
            calls += 1
            result = dict(_passed_command(_argv, **_kwargs))
            if calls > 1:
                result["status"] = "failed"
                result["returncode"] = 1
                result["_diagnostic_text"] = "deterministic post-verification failure"
            return result

        original = (self.root / "src/sira/example.py").read_bytes()
        report = run_engineering_runtime_handoff(
            self.root,
            self.target,
            self.evidence,
            self.research,
            worker_task_id="fixture-rollback",
            writer_factory=self._writer_factory,
            command_runner=fail_after_candidate_verification,
            state_root=self.root.parent / "external-state-rollback",
        )

        self.assertGreaterEqual(calls, 2)
        self.assertEqual(report["status"], "rolled_back")
        self.assertEqual(report["outcome"], "engineering_post_verification_failed")
        self.assertTrue(report["promotion"]["rollback_performed"])
        self.assertTrue(report["promotion"]["rollback_verified"])
        self.assertFalse(report["promotion"]["promotion_performed"])
        self.assertEqual(
            (self.root / "src/sira/example.py").read_bytes(), original
        )
        self.assertNotEqual(report["outcome_memory"]["status"], "validated")
        artifact = Path(report["outcome_memory"]["artifact"])
        self.assertEqual(
            hashlib.sha256(artifact.read_bytes()).hexdigest(),
            report["outcome_memory"]["artifact_sha256"],
        )
        payload = json.loads(artifact.read_text(encoding="utf-8"))
        self.assertEqual(payload["outcome"], "engineering_post_verification_failed")
        self.assertTrue(payload["promotion"]["rollback_verified"])

    def test_replaying_same_terminal_handoff_is_idempotent_and_conflicts_fail_closed(self):
        report = {
            "handoff_id": "ohf_" + "a" * 32,
            "opportunity_id": self.target["opportunity_id"],
            "research_id": self.research["research_id"],
            "status": "denied",
            "outcome": "fixture_authorization_denied",
            "promotion_performed": False,
            "promotion": None,
        }
        first = _finish(self.root, self.evidence["opportunity"], report)
        second = _finish(self.root, self.evidence["opportunity"], dict(report))
        self.assertEqual(first["outcome_memory"]["memory_id"], second["outcome_memory"]["memory_id"])
        self.assertFalse(second["outcome_memory"]["inserted"])
        memory = MemoryStore(self.root).show(first["outcome_memory"]["memory_id"])
        self.assertEqual(len(memory["occurrences"]), 1)

        conflicting = dict(report)
        conflicting["outcome"] = "promotion_committed"
        with self.assertRaises(ValueError):
            _finish(self.root, self.evidence["opportunity"], conflicting)


if __name__ == "__main__":
    unittest.main()
