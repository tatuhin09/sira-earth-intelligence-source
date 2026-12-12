"""Check development fixtures without loading any private holdout artifact."""

import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sira.phase1b_approval import GateRejected
from sira.phase1b_evaluation import fixture_prompts
from sira.phase1b_overlap import require_disjoint


class SyntheticOverlapTests(unittest.TestCase):
    def test_sixty_four_development_items_are_disjoint(self):
        path = ROOT / "benchmarks" / "synthetic_dev" / "phase1b.jsonl"
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(records), 64)
        self.assertEqual(len({record["id"] for record in records}), 64)
        self.assertEqual(len({record["prompt"] for record in records}), 64)
        self.assertTrue(all(record["answer"] for record in records))
        require_disjoint(tuple(record["prompt"] for record in records), fixture_prompts())

    def test_exact_hash_overlap_with_normalization(self):
        original = fixture_prompts()[0]
        with self.assertRaisesRegex(GateRejected, "exact overlap"):
            require_disjoint((original.upper() + "  ",), (original,))

    def test_lexical_near_duplicate_overlap(self):
        original = fixture_prompts()[0]
        with self.assertRaisesRegex(GateRejected, "near-duplicate overlap"):
            require_disjoint((original.replace("packets", "messages", 1),), (original,))
