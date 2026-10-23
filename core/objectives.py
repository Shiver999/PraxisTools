"""Data-aware bounds for comparing soft objectives on a common score scale.

Bounds ignore interactions with other objectives and hard constraints. They are
conservative, not promises that an objective's best score can be reached.
"""

import math


PRIORITY_LABELS = ("Very low", "Low", "Medium", "High", "Very high")
PRIORITY_WEIGHTS = (1, 2, 4, 8, 16)


def weight_value(value):
    try:
        weight = float(value)
    except (ValueError, TypeError):
        raise ValueError("Objective weights must be finite, non-negative numbers.") from None
    if not math.isfinite(weight) or weight < 0:
        raise ValueError("Objective weights must be finite, non-negative numbers.")
    return int(weight) if weight.is_integer() else weight


class ObjectiveScores:
    def __init__(self, normalized=False):
        self.normalized = normalized
        self.terms = []

    def add(self, expression, weight, lower, upper):
        weight = weight_value(weight)
        if not weight:
            return
        if self.normalized:
            if upper <= lower:
                return  # No possible variation: this objective cannot affect assignments.
            self.terms.append((weight / (upper - lower)) * (expression - lower))
        else:
            self.terms.append(weight * expression)


def categorical_bounds(counts, capacities):
    counts = [c for c in counts if c > 0]
    if not counts or not capacities:
        return 0, 0
    lower = sum(math.ceil(c / max(capacities)) for c in counts)
    upper = min(sum(min(c, len(capacities)) for c in counts),
                sum(min(capacity, len(counts)) for capacity in capacities))
    return lower, upper


def pair_bounds(counts, capacities):
    """Bounds on sum(c*(c-1)): the solver's ordered matching-pair score."""
    if not capacities:
        return 0, 0
    lower = upper = 0
    for count in counts:
        q, r = divmod(count, len(capacities))
        lower += r * q * (q + 1) + (len(capacities) - r) * q * (q - 1)
        remaining = count
        for capacity in sorted(capacities, reverse=True):
            take = min(remaining, capacity)
            upper += take * (take - 1)
            remaining -= take
    return lower, min(upper, sum(c * (c - 1) for c in capacities))
