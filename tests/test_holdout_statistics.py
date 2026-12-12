"""Regression cases for the proposed paired holdout bounds."""

from fractions import Fraction
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sira.holdout_statistics import assess_paired_improvement


class PairedHoldoutTests(unittest.TestCase):
    def test_five_gains_zero_losses_pass_both_checks(self):
        result = assess_paired_improvement(gains=5, losses=0)
        self.assertEqual(result.net_gain, 5)
        self.assertEqual(result.p_value, Fraction(1, 32))
        self.assertTrue(result.meets_net_minimum)
        self.assertTrue(result.passes_paired_test)

    def test_six_gains_one_loss_pass_net_minimum_and_fail_paired_test(self):
        result = assess_paired_improvement(gains=6, losses=1)
        self.assertEqual(result.net_gain, 5)
        self.assertEqual(result.p_value, Fraction(1, 16))
        self.assertTrue(result.meets_net_minimum)
        self.assertFalse(result.passes_paired_test)
