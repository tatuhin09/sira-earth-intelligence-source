import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sira.cyber_experience import ExperienceSearch, evaluate


class CyberExperienceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_replay_is_durable_and_source_bound(self):
        search = ExperienceSearch(self.root)
        saved = search.path.read_bytes()
        query = search.lessons["PR.DS-01.224"]["excerpt"]
        match = ExperienceSearch(self.root).context(query)
        self.assertEqual(match["experience"]["passage_id"], "PR.DS-01.224")
        self.assertEqual(match["evidence"][0]["id"], "PR.DS-01")
        self.assertEqual(search.path.read_bytes(), saved)
        search.path.write_text("{}")
        with self.assertRaises(ValueError):
            ExperienceSearch(self.root)

    def test_explicit_id_and_unmatched_terms(self):
        search = ExperienceSearch(self.root)
        for query, ids in [("ZZ.ZZ-00", []), ("123456789876", []), ("pr.ds-11", ["PR.DS-11"])]:
            result = search.context(query)
            self.assertIsNone(result["experience"])
            self.assertEqual([r["id"] for r in result["evidence"]], ids)

    def test_diagnostic_accounting(self):
        result = evaluate(self.root)
        self.assertTrue(Path(result["report"]).exists())
        replay = result["replay"]
        self.assertEqual((replay["tasks"], replay["baseline_top3"], replay["candidate_top3"]), (14, 0, 14))
        for group, count in [("other_catalog_examples", 345), ("new_wording", 12)]:
            metrics = result[group]
            self.assertEqual(metrics["tasks"], count)
            self.assertEqual(metrics["baseline_top3"] + len(metrics["gains"]) - len(metrics["regressions"]),
                             metrics["candidate_top3"])
        self.assertEqual(json.loads(Path(result["report"]).read_text())["transfer_sha256"], result["transfer_sha256"])
