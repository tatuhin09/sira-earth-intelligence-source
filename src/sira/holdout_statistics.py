"""Pure statistics for the proposed 50-item paired holdout comparison."""

from fractions import Fraction
from math import comb
from typing import NamedTuple


class PairedImprovement(NamedTuple):
    net_gain: int
    p_value: Fraction
    meets_net_minimum: bool
    passes_paired_test: bool


def assess_paired_improvement(gains: int, losses: int) -> PairedImprovement:
    """Report the two statistical checks without authorizing promotion."""
    if type(gains) is not int or type(losses) is not int or min(gains, losses) < 0:
        raise ValueError("gains and losses must be nonnegative integers")
    discordant = gains + losses
    if discordant > 50:
        raise ValueError("at most 50 holdout items can be discordant")
    tail = sum(comb(discordant, wins) for wins in range(gains, discordant + 1))
    p_value = Fraction(tail, 2 ** discordant)
    net_gain = gains - losses
    return PairedImprovement(net_gain, p_value, net_gain >= 5, p_value <= Fraction(1, 20))
