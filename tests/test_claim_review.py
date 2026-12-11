"""Phase 1a regression coverage with synthetic sources and isolated local storage."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sira import library
from sira.claim_independence import canonical_url
from sira.claim_review import ClaimReviewStore
from sira.cli import main
from sira.knowledge_consolidation import KnowledgeConsolidationStore
from sira.models import utc_now


CLAIM = "Project Cedar uses four sensors."
ARTICLE = ("The Cedar station relies on four dedicated sensors recording humidity and temperature "
           "around the reservoir. Staff recalibrate the equipment independently every month.")
INDEPENDENT = ("An external site visit counted one humidity probe and three thermometers at Cedar. "
               "The team tracked each instrument on a field worksheet.")


class ClaimReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "sira"
        self.root.mkdir()
        self.store = ClaimReviewStore(self.root)

    def source(self, hostname, publisher, content, **metadata):
        return {"url": f"https://{hostname}/cedar", "publisher": publisher, "content": content, **metadata}

    def test_url_normalization_preserves_meaningful_parameters(self):
        self.assertEqual(
            canonical_url("http://WWW.Example.org:80/find?z=1&filter=a&filter=b&utm_source=x#result"),
            "https://example.org/find?filter=a&filter=b&z=1")
        self.assertNotEqual(canonical_url("https://example.org/?filter=a&filter=b"),
                            canonical_url("https://example.org/?filter=b&filter=a"))
        with self.assertRaisesRegex(ValueError, "invalid source URL"):
            canonical_url("https://user:pass@example.org")

    def test_duplicate_and_syndication_fixtures(self):
        original = self.source("cedar.example", "cedar", ARTICLE)
        fixtures = [
            ("canonical_or_original_url",
             {"url": "http://www.cedar.example/cedar?utm_campaign=fixture#heading",
              "publisher": "alternate-id", "content": INDEPENDENT}),
            ("canonical_or_original_url",
             self.source("redirect.example", "different-id", INDEPENDENT,
                         canonical_url="https://cedar.example/cedar")),
            ("canonical_or_original_url",
             self.source("syndicate.example", "other-site", INDEPENDENT,
                         origin_url="https://cedar.example/cedar")),
            ("same_content_hash", self.source("mirror.example", "mirror", "  " + ARTICLE.upper())),
        ]
        for expected, duplicate in fixtures:
            with self.subTest(expected=expected):
                result = self.store.propose({"claim": CLAIM, "evidence": [original, duplicate]})
                detail = self.store.show(result["id"])
                self.assertEqual(detail["status"], "quarantined")
                self.assertEqual(detail["possible_independent_sources"], 1)
                self.assertIn(expected, detail["independence"]["links"][0]["reasons"])
                with self.assertRaisesRegex(ValueError, "distinct origin groups"):
                    self.store.review(result["id"], approve=True, support=(1, 2))

    def test_transitive_copy_chain_is_one_origin_and_blocks_endpoint_approval(self):
        original = self.source("cedar.example", "cedar", ARTICLE)
        mirror = self.source("mirror.example", "mirror", ARTICLE)
        syndicated = self.source("other.example", "other", INDEPENDENT,
                                 origin_url="https://mirror.example/cedar")
        result = self.store.propose({"claim": CLAIM, "evidence": [original, mirror, syndicated]})
        detail = self.store.show(result["id"])
        assessment = detail["independence"]
        self.assertEqual([link["evidence"] for link in assessment["links"]], [[1, 2], [2, 3]])
        self.assertEqual(assessment["groups"], [1, 1, 1])
        self.assertEqual(assessment["eligible"], [1, 2, 3])
        self.assertEqual(detail["possible_independent_sources"], 1)
        with self.assertRaisesRegex(ValueError, "distinct origin groups"):
            self.store.review(result["id"], approve=True, support=(1, 3))
        self.assertEqual(self.store.show(result["id"])["status"], "quarantined")

    def test_same_publisher_articles_cannot_approve_even_across_domains(self):
        original = self.source("cedar.example", "cedar", ARTICLE)
        fixtures = [
            self.source("cedar-international.example", "cedar", INDEPENDENT),
            {**original, "url": "https://cedar.example/other-report",
             "publisher": "alternate-id", "content": INDEPENDENT},
        ]
        for second_article in fixtures:
            with self.subTest(url=second_article["url"]):
                result = self.store.propose({"claim": CLAIM, "evidence": [original, second_article]})
                assessment = self.store.show(result["id"])["independence"]
                self.assertEqual(assessment["groups"], [1, 1])
                self.assertEqual(assessment["links"], [{"evidence": [1, 2], "reasons": ["same_publisher"]}])
                with self.assertRaisesRegex(ValueError, "distinct origin groups"):
                    self.store.review(result["id"], approve=True, support=(1, 2))

    def test_near_duplicate_threshold_and_independent_same_topic(self):
        # Twenty distinct trigrams. One interior word change removes three shared
        # trigrams (17/20); two adjacent changes remove four (16/20).
        passage = ("Cedar field observers counted four instruments beside the reservoir and recorded "
                   "device serial numbers before checking readings twice daily throughout the winter.")
        original = self.source("cedar.example", "cedar", passage)
        fixtures = [
            ("exactly 85%", passage.replace("recorded", "logged"), True),
            ("80%", passage.replace("recorded device", "logged equipment"), False),
            ("independent account on the same topic", INDEPENDENT, False),
        ]
        for label, text, linked in fixtures:
            with self.subTest(label=label):
                second = self.source("external.example", "external", text)
                result = self.store.propose({"claim": CLAIM, "evidence": [original, second]})
                links = self.store.show(result["id"])["independence"]["links"]
                if linked:
                    self.assertEqual(links, [{"evidence": [1, 2], "reasons": ["near_duplicate"]}])
                    self.assertEqual(result["possible_independent_sources"], 1)
                else:
                    self.assertEqual(links, [])
                    self.assertEqual(result["possible_independent_sources"], 2)

    def test_unknown_publisher_cannot_count_as_support(self):
        original = self.source("cedar.example", "cedar", ARTICLE)
        unknown = self.source("external.example", None, INDEPENDENT)
        result = self.store.propose({"claim": CLAIM, "evidence": [original, unknown]})
        detail = self.store.show(result["id"])
        self.assertEqual(detail["independence"]["groups"], [1, 2])
        self.assertEqual(detail["independence"]["eligible"], [1])
        with self.assertRaisesRegex(ValueError, "distinct origin groups"):
            self.store.review(result["id"], approve=True, support=(1, 2))

    def test_rejection_is_durable_and_exact_replays_do_not_reset_review(self):
        payload = {"claim": CLAIM}
        proposed = self.store.propose(payload)
        self.assertEqual(self.store.list(), [proposed])
        rejected = self.store.review(proposed["id"], approve=False, note="No evidence available")
        reloaded = ClaimReviewStore(self.root)
        self.assertEqual(reloaded.propose(payload), rejected)
        self.assertEqual(reloaded.list(), [])
        self.assertEqual(reloaded.list(status="rejected"), [rejected])
        self.assertEqual(reloaded.show(proposed["id"])["decision"]["note"], "No evidence available")
        with self.assertRaisesRegex(ValueError, "already reviewed"):
            reloaded.review(proposed["id"], approve=False)

    def test_competing_owner_decisions_record_one_result(self):
        original = self.source("cedar.example", "cedar", ARTICLE)
        independent = self.source("external.example", "external", INDEPENDENT)
        proposed = self.store.propose({"claim": CLAIM, "evidence": [original, independent]})

        def decide(approve):
            return self.store.review(proposed["id"], approve=approve, support=(1, 2) if approve else ())

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(decide, approve) for approve in (True, False)]
        accepted = [result.result() for result in futures if result.exception() is None]
        errors = [result.exception() for result in futures if result.exception() is not None]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertEqual(str(errors[0]), "claim proposal already reviewed")
        detail = self.store.show(proposed["id"])
        self.assertEqual(detail["decision"]["status"], accepted[0]["status"])

    def run_cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()) as errors:
            code = main(["--root", str(self.root), "claims", *args])
        self.assertEqual(code, 0, errors.getvalue())
        return json.loads(output.getvalue())

    def test_cli_fts_review_remains_separate_from_active_knowledge(self):
        corpus = self.base / "corpus"
        corpus.mkdir()
        library.init_library(self.root, corpus)
        for publisher, text in (("cedar", ARTICLE), ("external-team", INDEPENDENT),
                                ("untrusted", "Cedar also uses four sensors according to my note.")):
            document = corpus / "collections" / publisher / publisher / "facts.md"
            document.parent.mkdir(parents=True)
            document.write_text(text, encoding="utf-8")
            if publisher != "untrusted":
                library.set_trust(self.root, publisher, "official_documentation")
        with patch("sira.library._free_bytes", return_value=10 * 1024**3):
            library.scan(self.root)
            library.index(self.root)

        active = KnowledgeConsolidationStore(self.root)
        previous_claim = "Existing verified fixture."
        for i, host in enumerate(("one.example", "two.example"), 1):
            active.record_evidence(
                "claim.existing", previous_claim, evidence_id=f"ev.existing.{i}",
                source_id=f"S{i}", source_url=f"https://{host}/fixture", confidence=0.95,
                verifier_kind="readable_official_source", evidence_sha256="a" * 64,
                retrieved_at=utc_now(), verified=True)
        active.consolidate("claim.existing", stale_after_days=180)
        active_files = [path for path in (self.root / "memory").rglob("*") if path.is_file()]
        self.assertTrue(active_files)
        before = {path: path.read_bytes() for path in active_files}

        proposal = self.base / "proposal.json"
        proposal.write_text(json.dumps({"claim": CLAIM, "library_query": "Cedar"}), encoding="utf-8")
        with patch("socket.create_connection", side_effect=AssertionError("must remain offline")):
            candidate = self.run_cli("propose", str(proposal))
            self.assertEqual(self.run_cli("list"), [candidate])
            detail = self.run_cli("show", candidate["id"])
            self.assertEqual(detail["status"], "quarantined")
            self.assertEqual(detail["possible_independent_sources"], 2)
            self.assertEqual([row["number"] for row in detail["evidence"]], [1, 2])
            self.assertEqual({row["publisher"] for row in detail["evidence"]}, {"cedar", "external-team"})
            self.assertTrue(all(len(row["file_sha256"]) == 64 for row in detail["evidence"]))
            decision = self.run_cli("approve", candidate["id"], "--support", "1", "2")
            self.assertEqual(decision["status"], "owner_approved")
            audit = self.run_cli("show", candidate["id"])["decision"]
            self.assertEqual(audit["support"], [1, 2])
            self.assertEqual(audit["status"], "owner_approved")
            self.assertRegex(audit["reviewed_at"], r"(Z|\+00:00)$")
            self.assertEqual(self.run_cli("propose", str(proposal)), decision)
            with self.assertRaisesRegex(ValueError, "already reviewed"):
                self.store.review(candidate["id"], approve=False)
            self.assertEqual(self.run_cli("show", candidate["id"])["decision"], audit)
        self.assertEqual(before, {path: path.read_bytes() for path in active_files})
        self.assertEqual(self.run_cli("list"), [])
        private = self.store.directory
        self.assertEqual(private.stat().st_mode & 0o077, 0)
        self.assertEqual((private / "queue.sqlite3").stat().st_mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main()
