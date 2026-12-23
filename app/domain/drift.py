"""Population Stability Index. A common rule of thumb: below 0.1 stable, 0.1 to 0.25 watch, above 0.25 investigate."""

import math
from bisect import bisect_right
from collections.abc import Sequence

SCORE_EDGES = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)


def histogram(values: Sequence[float], edges: Sequence[float] = SCORE_EDGES) -> list[int]:
    counts = [0] * (len(edges) + 1)
    for value in values:
        counts[bisect_right(edges, value)] += 1
    return counts


def psi(expected: Sequence[int], actual: Sequence[int], epsilon: float = 1e-4) -> float:
    if len(expected) != len(actual):
        raise ValueError("histograms must have the same number of bins")
    total_expected, total_actual = sum(expected), sum(actual)
    if not total_expected or not total_actual:
        raise ValueError("histograms must not be empty")
    result = 0.0
    for e, a in zip(expected, actual, strict=True):
        pe, pa = max(e / total_expected, epsilon), max(a / total_actual, epsilon)
        result += (pa - pe) * math.log(pa / pe)
    return result
