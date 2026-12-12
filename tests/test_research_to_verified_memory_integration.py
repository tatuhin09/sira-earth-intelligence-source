from __future__ import annotations

import hashlib
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sira.desktop_research import (
    DesktopResearchJobStore,
    create_research_job,
    run_research_job,
)
from sira.desktop_research_memory import ingest_verified_desktop_research
from sira.knowledge_consolidation import KnowledgeConsolidationStore
from sira.memory import MemoryStore
from sira.research_mesh import research_mesh_plan


class _NetworkUseError(AssertionError):
    pass


class _ForbiddenSocket:
    def __init__(self, *args, **kwargs):
        raise _NetworkUseError("offline integration test attempted network access")


def _papers_report(count: int = 2) -> dict[str, object]:
    return {
        "status": "completed",
        "answer": "The bounded fixture is supported by [S1] and [S2].",
        "papers": [
            {
                "title": f"Bounded evidence paper {index}",
                "abstract": "Independent public evidence for the bounded fixture.",
                "doi": f"10.1234/sira-{index}",
                "url": f"https://source-{index}.example/paper",
                "provider": "fixture",
            }
            for index in range(1, count + 1)
        ],
        "metrics": {"api_requests": 0},
    }


class ResearchToVerifiedMemoryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_offline_research_is_verified_cited_and_learned_once(self):
        plan = research_mesh_plan(
            self.root,
            "scholarly",
            allow_metered=False,
            environ={},
            persist=True,
        )
        self.assertEqual(plan["schema"], "sira.research_mesh_plan.v1")
        self.assertGreaterEqual(plan["ready_capability_count"], 1)
        self.assertFalse(plan["provider_execution_performed"])
        self.assertFalse(plan["access_request_created"])
        self.assertFalse(plan["authority_granted"])
        self.assertFalse(plan["paid_spending"])

        job = create_research_job(
            self.root,
            "Research papers with bounded evidence for offline provenance",
        )
        paper_calls: list[tuple[str, int]] = []

        def papers_runner(_root: Path, query: str) -> dict[str, object]:
            paper_calls.append((query, 2))
            return _papers_report()

        with patch("socket.socket", _ForbiddenSocket), patch(
            "sira.desktop_research._maybe_synthesize",
            return_value=(None, None),
        ) as synthesis:
            result = run_research_job(
                self.root,
                job["job_id"],
                papers_runner=papers_runner,
            )
        synthesis.assert_called_once()

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["route"], "free_scholarly_papers")
        self.assertEqual(result["verification"]["status"], "verified_multi_evidence")
        self.assertEqual(result["verification"]["source_count"], 2)
        self.assertEqual(result["verification"]["independent_evidence_count"], 2)
        self.assertEqual(result["metrics"]["api_requests"], 0)
        self.assertEqual(result["metrics"]["metered_model_requests"], 0)
        self.assertEqual(result["metrics"]["paid_requests"], 0)
        self.assertEqual(len(paper_calls), 1)
        self.assertIn("[S1]", result["answer"])
        self.assertIn("[S2]", result["answer"])
        self.assertEqual(
            [source["url"] for source in result["sources"]],
            [
                "https://source-1.example/paper",
                "https://source-2.example/paper",
            ],
        )

        job_path = DesktopResearchJobStore(self.root).path(job["job_id"])
        original_bytes = job_path.read_bytes()
        original_sha256 = hashlib.sha256(original_bytes).hexdigest()

        first = ingest_verified_desktop_research(self.root, job["job_id"])
        replay = ingest_verified_desktop_research(self.root, job["job_id"])

        self.assertEqual(first["status"], "learned")
        self.assertEqual(first["occurrences_added"], 1)
        self.assertEqual(replay["status"], "learned")
        self.assertEqual(replay["occurrences_added"], 0)
        self.assertEqual(job_path.read_bytes(), original_bytes)

        memory = MemoryStore(self.root)
        self.assertEqual(memory.stats()["total_memories"], 1)
        row = memory.retrieve("Bounded evidence paper", limit=5)[0]
        self.assertEqual(row["status"], "researched")
        occurrence = memory.show(row["memory_id"])["occurrences"][0]
        self.assertEqual(occurrence["run_id"], job["job_id"])
        self.assertEqual(occurrence["artifact_sha256"], original_sha256)

        knowledge = KnowledgeConsolidationStore(self.root)
        self.assertEqual(knowledge.stats()["active_knowledge"], 0)
        self.assertEqual(
            knowledge.search("bounded evidence", limit=5),
            [],
            "source-memory ingestion must not be misreported as consolidated knowledge",
        )

    def test_insufficient_evidence_is_not_learned(self):
        plan = research_mesh_plan(
            self.root,
            "scholarly",
            allow_metered=False,
            environ={},
            persist=True,
        )
        self.assertFalse(plan["paid_spending"])

        job = create_research_job(
            self.root,
            "Research papers with insufficient bounded evidence",
        )
        with patch("socket.socket", _ForbiddenSocket), patch(
            "sira.desktop_research._maybe_synthesize",
            return_value=(None, None),
        ) as synthesis:
            result = run_research_job(
                self.root,
                job["job_id"],
                papers_runner=lambda _root, _query: _papers_report(1),
            )
        synthesis.assert_called_once()

        self.assertEqual(result["status"], "limited")
        self.assertEqual(result["verification"]["status"], "limited_evidence")
        self.assertEqual(result["verification"]["independent_evidence_count"], 1)
        self.assertEqual(
            ingest_verified_desktop_research(self.root, job["job_id"])["status"],
            "skipped",
        )
        self.assertEqual(MemoryStore(self.root).stats()["total_memories"], 0)


if __name__ == "__main__":
    unittest.main()
