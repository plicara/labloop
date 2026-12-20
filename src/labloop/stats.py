"""Small-sample statistics for the judge.

The choices here are measured, not assumed: see
``experiments/judge_statistics/RESULTS.md``. At the handful of rounds a slow
experiment affords, checking after every round and the asymptotic confidence
sequence both accepted identical code 10–20% of the time. A fixed number of
rounds and one exact Wilcoxon signed-rank test stayed at the nominal rate on
every machine model, outliers and heavy tails included.

Stdlib only, like the rest of the package.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass

__all__ = ["Interval", "mean_interval", "rounds_for", "t_quantile", "t_sf", "wilcoxon_greater"]


def wilcoxon_greater(differences: Sequence[float]) -> float:
    """Exact one-sided signed-rank p-value that the differences sit above zero.

    Zero differences are dropped, as in Wilcoxon's original test. Tied
    magnitudes get the mean of the ranks they span, and the null distribution
    is computed exactly for those ranks, so ties are not an approximation.
    Ties are the normal case for a deterministic metric such as an instruction
    count, where every round can produce the same difference.

    Valid whenever the differences are symmetric about zero under the null.
    With identical code and the order of the two runs randomized every round,
    each difference's sign is a coin flip, which is what makes it so.
    """
    nonzero = [d for d in differences if d != 0.0]
    n = len(nonzero)
    if n == 0:
        return 1.0
    order = sorted(range(n), key=lambda i: abs(nonzero[i]))
    doubled = [0] * n  # twice the mid-rank, so ties stay integers
    start = 0
    while start < n:
        end = start
        while end + 1 < n and abs(nonzero[order[end + 1]]) == abs(nonzero[order[start]]):
            end += 1
        rank_sum = (start + 1) + (end + 1)  # twice the mean of ranks start+1..end+1
        for k in range(start, end + 1):
            doubled[order[k]] = rank_sum
        start = end + 1
    observed = sum(w for w, d in zip(doubled, nonzero, strict=True) if d > 0)

    counts = [1]
    for w in doubled:
        grown = counts + [0] * w
        for total, ways in enumerate(counts):
            if ways:
                grown[total + w] += ways
        counts = grown
    return sum(counts[observed:]) / float(1 << n)


def _betacf(a: float, b: float, x: float) -> float:
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 3e-12:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def t_sf(t: float, df: int) -> float:
    """P(T > t) for Student's t with ``df`` degrees of freedom."""
    tail = 0.5 * _betainc(df / 2.0, 0.5, df / (df + t * t))
    return tail if t > 0 else 1.0 - tail


def t_quantile(p: float, df: int) -> float:
    """The t such that P(T <= t) = p, by bisection on :func:`t_sf`."""
    if not 0.0 < p < 1.0:
        raise ValueError("p must be strictly between 0 and 1")
    low, high = -1e3, 1e3
    for _ in range(200):
        mid = (low + high) / 2
        if 1.0 - t_sf(mid, df) < p:
            low = mid
        else:
            high = mid
    return (low + high) / 2


@dataclass(frozen=True)
class Interval:
    """A mean and its two-sided confidence interval."""

    mean: float
    low: float
    high: float
    level: float

    def to_dict(self) -> dict[str, float]:
        return {"mean": self.mean, "low": self.low, "high": self.high, "level": self.level}


def mean_interval(values: Sequence[float], level: float = 0.95) -> Interval:
    """The mean of ``values`` with a t-based confidence interval.

    With fewer than two values, or none that differ, the interval collapses
    to the mean: there is nothing to estimate a spread from.
    """
    if not values:
        raise ValueError("no values")
    mean = statistics.fmean(values)
    if len(values) < 2:
        return Interval(mean, mean, mean, level)
    sd = statistics.stdev(values)
    half = t_quantile(0.5 + level / 2, len(values) - 1) * sd / math.sqrt(len(values))
    return Interval(mean, mean - half, mean + half, level)


def rounds_for(sd_difference: float, effect: float, alpha: float = 0.05, power: float = 0.8) -> int:
    """Rounds needed to detect ``effect`` with the given power, at least six.

    A normal approximation for a one-sided test on paired differences whose
    standard deviation is ``sd_difference``. Six is the floor because with
    fewer rounds no exact signed-rank result can reach alpha = 0.05.
    """
    if effect <= 0:
        raise ValueError("effect must be positive")
    if sd_difference == 0:
        return 6
    normal = statistics.NormalDist()
    z = normal.inv_cdf(1 - alpha) + normal.inv_cdf(power)
    return max(6, math.ceil((z * sd_difference / effect) ** 2))
