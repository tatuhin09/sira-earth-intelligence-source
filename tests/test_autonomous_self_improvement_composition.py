import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sira.code_writer import CodeModelBatch
from sira.engineering_runtime import run_engineering_runtime_handoff
from sira.engineering_writer import EngineeringResearchBackedWriter
from sira.memory import MemoryStore
from sira.models import utc_now
from sira.papers import Paper, PaperBatch
from sira.runtime import RuntimeStateStore, run_unified_improvement_cycle
from sira.opportunity_research import research_opportunity_free


class _OfflinePaperProvider:
    name = "offline_fixture"
    cache_namespace = "offline_fixture_v1"

    def search(self, _query: str, _max_results: int) -> PaperBatch:
        return PaperBatch((
            Paper(
                paper_id="paper-1",
                title="Refactoring complex function control flow",
                abstract="A bounded refactoring improves maintainability.",
                authors=("Fixture Author",),
                year=2025,
                doi="10.1234/sira-paper-1",
                url="https://fixture.example/paper-1",
                open_access_pdf_url=None,
                retrieved_at=utc_now(),
                provider=self.name,
            ),
            Paper(
                paper_id="paper-2",
                title="Maintainability and behavior preservation in refactoring",
                abstract="Reducing branches preserves observable behavior.",
                authors=("Fixture Author",),
                year=2024,
                doi="10.1234/sira-paper-2",
                url="https://fixture.example/paper-2",
                open_access_pdf_url=None,
                retrieved_at=utc_now(),
                provider=self.name,
            ),
        ), api_requests=0)


class _OfflinePatchModel:
    name = "offline_fixture"
    model_id = "offline_fixture_v1"

    def generate_patch(self, _payload, _schema):
        return CodeModelBatch({
            "summary": "Reduce the fixture function branches.",
            "edits": [{
                "path": "src/sira/papers.py",
                "content": (
                    "def load_papers(value):\n"
                    "    return value if value else []\n"
                ),
                "reason": "Deterministic bounded offline candidate.",
            }],
        })


def _passing_command(_argv, **_kwargs):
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


class AutonomousSelfImprovementCompositionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.container = Path(self.tmp.name)
        self.root = self.container / "project"
        self.root.mkdir()
        self.state_root = self.container / "engineering-state"
        source = self.root / "src/sira/papers.py"
        source.parent.mkdir(parents=True)
        branches = "\n".join(
            f"    if value == {index}:\n        return value\n"
            for index in range(16)
        )
        source.write_text(
            "def load_papers(value):\n"
            f"{branches}"
            "    return []\n",
            encoding="utf-8",
        )
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "test_papers.py").write_text(
            "from src.sira.papers import load_papers\n\n"
            "def test_load_papers():\n"
            "    assert load_papers(1) == 1\n",
            encoding="utf-8",
        )
        RuntimeStateStore(self.root).save({
            "desired_state": "on",
            "worker_state": "running",
            "pid": None,
            "started_at": utc_now(),
            "heartbeat_at": utc_now(),
            "generation": 1,
        })

    def tearDown(self):
        state_root = self.state_root
        self.tmp.cleanup()
        self.assertFalse(state_root.exists())

    def _engineering_handoff(self, root, target, evidence, research, **kwargs):
        return run_engineering_runtime_handoff(
            root,
            target,
            evidence,
            research,
            writer_factory=lambda _root: EngineeringResearchBackedWriter(
                root,
                _OfflinePatchModel(),
            ),
            command_runner=_passing_command,
            state_root=self.state_root,
            **kwargs,
        )

    def test_real_selector_evidence_research_and_engineering_outcome_are_traceable(self):
        result = run_unified_improvement_cycle(
            self.root,
            1,
            opportunity_researcher=lambda root, evidence_id: research_opportunity_free(
                root,
                evidence_id,
                providers=(_OfflinePaperProvider(),),
                use_cache=False,
            ),
            engineering_handoff_runner=self._engineering_handoff,
            code_capability_preflight=lambda _root: {
                "status": "ready",
                "selected_provider_id": "gemini",
            },
            metered_attempt_recorder=lambda *_args, **_kwargs: {"recorded": True},
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["outcome"], "promotion_committed")
        self.assertTrue(result["promotion_performed"])
        self.assertEqual(result["target_kind"], "opportunity")
        self.assertTrue(result["target_selection_id"].startswith("ats_"))
        self.assertTrue(result["evidence_id"].startswith("oe_"))
        self.assertTrue(result["research_id"].startswith("or_"))
        self.assertTrue(result["handoff_id"].startswith("ohf_"))
        self.assertEqual(result["resource_usage"]["free_public_api_requests"], 0)
        self.assertEqual(result["resource_usage"]["metered_model_requests"], 0)
        self.assertEqual(result["resource_usage"].get("paid_requests", 0), 0)
        handoff = result["worker_coordination"]["code_result"]["handoff"]
        opportunity_id = result["opportunity_id"]
        self.assertTrue(opportunity_id)
        self.assertEqual(handoff["research_id"], result["research_id"])
        self.assertEqual(handoff["opportunity_id"], opportunity_id)
        self.assertEqual(handoff["outcome"], "promotion_committed")
        self.assertEqual(
            handoff["outcome_memory"]["origin"], "promotion_outcome"
        )
        cycle_payload = json.loads(
            (self.root / "runtime/last_cycle.json").read_text(encoding="utf-8")
        )
        self.assertEqual(cycle_payload["cycle_id"], result["cycle_id"])
        self.assertEqual(cycle_payload["target_selection_id"], result["target_selection_id"])
        self.assertEqual(cycle_payload["opportunity_id"], opportunity_id)
        self.assertEqual(cycle_payload["evidence_id"], result["evidence_id"])
        self.assertEqual(cycle_payload["research_id"], result["research_id"])
        self.assertEqual(cycle_payload["handoff_id"], result["handoff_id"])
        evidence_payload = json.loads(
            (
                self.root
                / "improvements/opportunities/evidence"
                / f"{result['evidence_id']}.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(
            evidence_payload["evidence_id"], result["evidence_id"]
        )
        self.assertEqual(
            evidence_payload["opportunity"]["opportunity_id"], opportunity_id
        )
        research_payload = json.loads(
            (
                self.root
                / "improvements/opportunities/research"
                / f"{result['research_id']}.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(research_payload["research_id"], result["research_id"])
        self.assertEqual(research_payload["evidence_id"], result["evidence_id"])
        self.assertEqual(research_payload["opportunity_id"], opportunity_id)
        self.assertEqual(research_payload["api_requests"], 0)
        self.assertEqual(research_payload["metered_model_requests"], 0)
        self.assertFalse(research_payload["paid_spending"])
        handoff_payload = json.loads(
            Path(handoff["artifact"]).read_text(encoding="utf-8")
        )
        self.assertEqual(handoff_payload["handoff_id"], result["handoff_id"])
        self.assertEqual(handoff_payload["opportunity_id"], opportunity_id)
        self.assertEqual(handoff_payload["research_id"], result["research_id"])
        self.assertEqual(handoff_payload["outcome"], "promotion_committed")
        memory = MemoryStore(self.root).show(
            handoff["outcome_memory"]["memory_id"]
        )
        self.assertEqual(memory["status"], "validated")
        occurrence = memory["occurrences"][0]
        self.assertEqual(occurrence["details"]["handoff_id"], result["handoff_id"])
        self.assertEqual(occurrence["details"]["opportunity_id"], opportunity_id)
        self.assertEqual(occurrence["details"]["research_id"], result["research_id"])
        self.assertEqual(occurrence["details"]["outcome"], "promotion_committed")
        outcome_path = Path(handoff["outcome_memory"]["artifact"])
        outcome_bytes = outcome_path.read_bytes()
        outcome_payload = json.loads(outcome_bytes)
        self.assertEqual(
            hashlib.sha256(outcome_bytes).hexdigest(),
            handoff["outcome_memory"]["artifact_sha256"],
        )
        self.assertEqual(outcome_payload["handoff_id"], result["handoff_id"])
        self.assertEqual(outcome_payload["opportunity_id"], opportunity_id)
        self.assertEqual(outcome_payload["research_id"], result["research_id"])
        self.assertEqual(outcome_payload["outcome"], "promotion_committed")
        self.assertTrue(outcome_payload["promotion_performed"])
        self.assertEqual(
            handoff["outcome_memory"]["artifact_sha256"],
            occurrence["artifact_sha256"],
        )
        self.assertTrue(
            (self.root / "improvements/opportunities/evidence").is_dir()
        )
        self.assertTrue(
            (self.root / "improvements/opportunities/research").is_dir()
        )


if __name__ == "__main__":
    unittest.main()
