"""Exercise the normal evidence packet path without public HTTP requests."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sira import library
from sira.cli import main
from sira.knowledge_consolidation import KnowledgeConsolidationStore
from sira.models import utc_now
from sira.papers import Paper
from sira.providers.wikimedia import KnowledgeRecord
from sira.research_context import build_research_context, reciprocal_rank_fusion


class ResearchContextTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.root = base / "sira"
        self.root.mkdir()
        self.corpus = base / "corpus"
        self.corpus.mkdir()
        library.init_library(self.root, self.corpus)

    def add_document(self, collection, text):
        document = self.corpus / "collections" / collection / "source" / "facts.md"
        document.parent.mkdir(parents=True)
        document.write_text(text, encoding="utf-8")

    def index(self):
        with patch("sira.library._free_bytes", return_value=10 * 1024**3):
            library.scan(self.root)
            library.index(self.root)

    def test_bangla_local_search_and_verified_memory_keep_distinct_provenance(self):
        self.add_document("manual", "বাংলা প্রমাণ অনুসন্ধান। SQLite indexes simplify lookup.")
        self.add_document("private", "বাংলা প্রমাণ অনুসন্ধান। Unreviewed note.")
        library.set_trust(self.root, "manual", "official_documentation")
        self.index()
        store = KnowledgeConsolidationStore(self.root)
        for index, host in enumerate(("docs.example.org", "reference.example.org"), start=1):
            store.record_evidence(
                "claim.sqlite", "SQLite indexes simplify lookup.", evidence_id=f"ev.sqlite.{index}",
                source_id=f"S{index}", source_url=f"https://{host}/sqlite", confidence=0.95,
                verifier_kind="readable_official_source", evidence_sha256="a" * 64,
                retrieved_at=utc_now(), verified=True,
            )
        store.consolidate("claim.sqlite", stale_after_days=180)

        with patch("sira.research_context.execute_research", side_effect=AssertionError("network")):
            bengali = build_research_context(self.root, "বাংলা প্রমাণ অনুসন্ধান")
            english = build_research_context(self.root, "SQLite indexes simplify lookup")

        self.assertEqual(bengali["status"], "context_ready")
        self.assertEqual(bengali["api_requests"], 0)
        self.assertEqual(len(bengali["evidence"]), 1)
        local = bengali["evidence"][0]
        self.assertEqual(local["verification"], "source_only")
        self.assertEqual(local["provenance"]["collection"], "manual")
        self.assertEqual(len(local["provenance"]["file_sha256"]), 64)
        verified = [row for row in english["evidence"] if row["kind"] == "memory_claim"]
        self.assertEqual(len(verified), 1)
        self.assertEqual(verified[0]["verification"], "previously_verified")
        self.assertEqual(len(verified[0]["provenance"]), 2)
        self.assertFalse(english["answer_generated"])

    def test_public_channels_receive_only_original_query_and_preserve_metadata_status(self):
        self.add_document("manual", "SQLite indexes simplify lookup. Journaling controls write durability.")
        library.set_trust(self.root, "manual", "technical_standard")
        self.index()
        question = "SQLite indexes and write durability"
        time = utc_now()
        paper = Paper("fixture", "An indexing paper", "Public metadata", (), 2026, None,
                      "https://example.org/paper", None, time, "crossref")
        reference = KnowledgeRecord("ref", "Databases", "Public snippet",
                                    "https://example.org/reference", "en", time, "wikimedia")
        calls = []

        def fixture(_root, request):
            calls.append(request)
            records = [paper] if request.capability == "paper_search" else [reference]
            return {"status": "completed", "api_requests": 1, "providers_attempted": [],
                    "records": records}

        with patch("sira.research_context.execute_research", side_effect=fixture):
            result = build_research_context(self.root, question, public_papers=True, public_reference=True)
        self.assertEqual([r.capability for r in calls], ["knowledge_search", "paper_search"])
        self.assertTrue(all(r.query == question and not r.allow_metered for r in calls))
        self.assertEqual(result["api_requests"], 2)
        self.assertEqual(len(result["sources"]["local_library"]["queries"]), 3)
        self.assertEqual({r["verification"] for r in result["evidence"]}, {"metadata_only", "source_only"})
        self.assertEqual(len({r["citation_id"] for r in result["evidence"]}), len(result["evidence"]))

    def test_fusion_deduplicates_stable_ids_within_and_across_lists(self):
        a, b, c = ({"source_key": key} for key in "abc")
        fused = reciprocal_rank_fusion([[a, a, b], [b, c], [b]])
        self.assertEqual([row["source_key"] for row in fused], ["b", "a", "c"])
        self.assertEqual(fused[1]["ranking_score"], round(1 / 61, 8))

    def test_cli_reports_insufficient_evidence_without_activating_public_search(self):
        output = io.StringIO()
        with redirect_stdout(output), patch("sira.research_context.execute_research") as public:
            code = main(["--root", str(self.root), "research-context", "No matches", "--limit", "2"])
        public.assert_not_called()
        self.assertEqual(code, 0)
        packet = json.loads(output.getvalue())
        self.assertEqual(packet["status"], "insufficient_evidence")
        self.assertEqual(packet["evidence"], [])
        self.assertEqual(packet["api_requests"], 0)


if __name__ == "__main__":
    unittest.main()
