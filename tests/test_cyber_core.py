import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sira import cyber, cyber_benchmark as bench
from sira.cli import main


class CyberTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = cyber.DefenseIndex()

    def test_catalog_integrity(self):
        self.assertEqual(len(self.index.outcomes), 106)
        self.assertEqual(len(self.index.passages), 469)
        with patch.object(cyber, "DIGEST", "0" * 64), self.assertRaises(ValueError):
            cyber.DefenseIndex()

    def test_evidence_and_links(self):
        result = self.index.context("ব্যাকআপ পরীক্ষা", 1)["evidence"][0]
        self.assertEqual(result["id"], "PR.DS-11")
        self.assertEqual(result["excerpt_sha256"], hashlib.sha256(result["excerpt"].encode()).hexdigest())
        self.assertIn("usnistgov/oscal-content/blob/", result["url"])
        related = self.index.related("pr.ds-11")
        self.assertIn("PR.DS-01", related["siblings"])
        for key, text in related["examples"].items():
            self.assertEqual(self.index.search(key)[0]["excerpt"], text)

    def test_unknown_and_invalid(self):
        for question in ("zz.zz-88 backups", "Which pizza is delicious?", "আজকের আবহাওয়া"):
            self.assertEqual(self.index.context(question)["status"], "insufficient_evidence")
        for q, n in [("", 3), ("x"*501, 1), ("x", 0), ("x", 11)]:
            with self.assertRaises(ValueError):
                self.index.search(q, n)

    def test_aggregate_counts(self):
        review = cyber.review_window
        for counts in ({}, {"unknown": 1}, {"logging_gaps": True}, {"auth_failures": -1}):
            with self.assertRaises(ValueError):
                review(self.index, counts)
        self.assertEqual(review(self.index, {"auth_failures": 4})["status"], "incomplete")
        result = review(self.index, dict.fromkeys(cyber.RULES, 5))
        self.assertEqual(len(result["findings"]), 6)
        self.assertFalse(result["actions_taken"])

    def test_out_of_order_events(self):
        stream = io.StringIO("".join(json.dumps({"at": t, "signal": "auth_failures", "count": n})
                                     + "\n" for t, n in [(900, 4), (899, 3), (0, 2)]))
        first, second = cyber.review_events(self.index, stream)["windows"]
        self.assertEqual(first["findings"][0]["count"], 5)
        self.assertEqual(second["start_unix"], 900)
        self.assertEqual(second["status"], "incomplete")

    def test_invalid_batch_does_not_echo_inputs(self):
        for raw in ('{"at":1,"at":2,"signal":"logging_gaps","count":1}', "x"*513, "",
                    '{"at":1,"signal":"logging_gaps","count":1,"token":"PRIVATE"}',
                    '{"at":false,"signal":"logging_gaps","count":1}'):
            out, err = io.StringIO(), io.StringIO()
            with patch("sys.stdin", io.StringIO(raw)), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                self.assertEqual(main(["cyber", "logs"]), 2)
            self.assertEqual(out.getvalue(), "")
            self.assertNotIn("PRIVATE", err.getvalue())

    def test_public_baselines(self):
        with TemporaryDirectory() as directory:
            run = bench.benchmark(Path(directory))
            self.assertTrue(Path(run["report"]).is_file())
        for metrics in run["metrics"]["expanded"].values():
            self.assertEqual(metrics["hit_at_3"], 20)
            self.assertEqual(metrics["correct_abstentions"], 4)
        self.assertEqual(run["window_checks"]["passed"], 4)
        diag = run["statement_only_diagnostic"]
        self.assertEqual(diag["tasks"], 63)
        score = diag["metrics"]["fused"]["hit_at_3"]
        self.assertGreaterEqual(score, diag["metrics"]["bm25"]["hit_at_3"])
        self.assertEqual(63 - score, len(diag["review_queue"]))
        self.assertFalse(diag["activated"])
        self.assertEqual(len(cyber.StatementRanker().index.passages), 106)

    def test_dataset_is_disjoint_and_unambiguous(self):
        with TemporaryDirectory() as directory:
            export = bench.training_examples(Path(directory))
            rows = json.loads(Path(export["file"]).read_text())["rows"]
            with patch.object(bench, "CASES", Path(export["file"])), self.assertRaises(ValueError):
                bench.training_examples(Path(directory))
        self.assertEqual(export["status"], "review_required")
        self.assertEqual(export["excluded_duplicates"], 4)
        self.assertEqual(len(rows), 296)
        self.assertEqual(len({tuple(cyber.words(r["input"])) for r in rows}), len(rows))
        cases = json.loads(bench.CASES.read_text())
        dev = {c["expected"] for c in cases}
        self.assertTrue(dev.isdisjoint(r["outcome_id"] for r in rows))
        inputs = {tuple(cyber.words(text)) for code in dev if code
                  for text in self.index.outcomes[code]["examples"].values()}
        self.assertTrue(inputs.isdisjoint(tuple(cyber.words(r["input"])) for r in rows))

    def test_hardware_optional(self):
        with patch.dict(sys.modules, {"torch": None}):
            self.assertEqual(bench.hardware()["status"], "torch_unavailable")
