"""Which decision rule should `labloop judge` use, and what should it report?

The judge measures an incumbent A and a candidate B in rounds, one run of
each per round, and must say accepted, rejected or inconclusive. A slow
experiment affords a handful of rounds, so the rule has to be valid at small
n, and it should stop early when the answer is already clear. Two questions,
from the 2026-12-19 research note:

Part 1, the rule. Six rules on paired differences d = A - B (minimize, so a
positive d is an improvement), one-sided at ALPHA, on six machines with known
behaviour. An accept with no true effect is a false accept; the target is at
most ALPHA.

  fixed_t6, fixed_t12  one t-test after exactly 6 or 12 rounds.
  fixed_wilcoxon12     one exact Wilcoxon signed-rank test after 12 rounds.
  peek_t               a t-test after every round, stopping at the first
                       significant one: the mistake to demonstrate.
  looks_t              t-tests at rounds 4, 8 and 16, at ALPHA / 3 each.
  looks_wilcoxon       exact Wilcoxon signed-rank tests at rounds 6, 10 and
                       16, at ALPHA / 3 each. Valid for any symmetric noise:
                       with A and B identical and the order randomized, the
                       sign of each round's difference is a coin flip.
  asymp_cs             the asymptotic confidence sequence of Waudby-Smith et
                       al., checked after every round from the second.

Part 1 also runs a fixed A-then-B order against a randomized order per round
(RMIT), on the machines where order can matter.

Part 2, a session. An agent submits 40 ideas, most of them useless and some
small real gains, to the chosen rule on a drifting machine. Three agent
policies differ in how they use feedback: submit once; resubmit while
inconclusive (coarse feedback); resubmit while the point estimate is positive
(exact feedback). For each, it records the true total gain of what was
accepted against three ways of reporting it: summing the estimates from the
deciding rounds, summing estimates from four fresh rounds after each verdict,
and one final interleaved audit of the last accepted state against the
baseline.

Pure simulation: no labloop code runs, because the judge does not exist yet.
Seeded, stdlib only, like the package.

Usage: python experiments/judge_statistics/simulate.py [REPS]
"""

from __future__ import annotations

import json
import math
import random
import statistics
import sys
from collections.abc import Callable
from functools import cache
from pathlib import Path

ALPHA = 0.05
MAX_ROUNDS = 16
HERE = Path(__file__).resolve().parent


# Student's t, from the regularized incomplete beta function (Numerical Recipes).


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
    """P(T > t) for Student's t with df degrees of freedom."""
    tail = 0.5 * _betainc(df / 2.0, 0.5, df / (df + t * t))
    return tail if t > 0 else 1.0 - tail


def t_p_greater(d: list[float]) -> float:
    """One-sided p-value that the mean of d is greater than zero."""
    n = len(d)
    sd = statistics.stdev(d)
    if sd == 0.0:
        return 0.0 if statistics.fmean(d) > 0 else 1.0
    return t_sf(statistics.fmean(d) / (sd / math.sqrt(n)), n - 1)


@cache
def _wilcoxon_tail(n: int) -> tuple[float, ...]:
    """tail[w] = P(W+ >= w) under the null, for n untied nonzero differences."""
    counts = [1]
    for k in range(1, n + 1):
        grown = counts + [0] * k
        for s, c in enumerate(counts):
            grown[s + k] += c
        counts = grown
    total = 2**n
    tail = [0.0] * (len(counts) + 1)
    running = 0
    for w in range(len(counts) - 1, -1, -1):
        running += counts[w]
        tail[w] = running / total
    return tuple(tail)


def wilcoxon_p_greater(d: list[float]) -> float:
    """Exact one-sided signed-rank p-value that d is shifted above zero."""
    nonzero = [x for x in d if x != 0.0]
    n = len(nonzero)
    if n == 0:
        return 1.0
    ranked = sorted(range(n), key=lambda i: abs(nonzero[i]))
    w = sum(rank + 1 for rank, i in enumerate(ranked) if nonzero[i] > 0)
    return _wilcoxon_tail(n)[w]


def asymp_cs_bounds(d: list[float]) -> tuple[float, float]:
    """Waudby-Smith et al.'s asymptotic confidence sequence, two-sided at ALPHA."""
    n = len(d)
    target = 8  # the round count the boundary is tightest at
    rho2 = (-2 * math.log(ALPHA) + math.log(-2 * math.log(ALPHA) + 1)) / target
    half = statistics.stdev(d) * math.sqrt(
        2 * (n * rho2 + 1) / (n * n * rho2) * math.log(math.sqrt(n * rho2 + 1) / ALPHA)
    )
    mean = statistics.fmean(d)
    return mean - half, mean + half


# Decision rules: given the differences so far, "accept", "reject" or None to continue.

Rule = Callable[[list[float]], str | None]


def _looks(rounds: tuple[int, ...], p_greater: Callable[[list[float]], float]) -> Rule:
    level = ALPHA / len(rounds)

    def rule(d: list[float]) -> str | None:
        if len(d) not in rounds:
            return None
        if p_greater(d) < level:
            return "accept"
        if p_greater([-x for x in d]) < level:
            return "reject"
        return "inconclusive" if len(d) == rounds[-1] else None

    return rule


def _peek_t(d: list[float]) -> str | None:
    if len(d) < 3:
        return None
    if t_p_greater(d) < ALPHA:
        return "accept"
    if t_p_greater([-x for x in d]) < ALPHA:
        return "reject"
    return "inconclusive" if len(d) == MAX_ROUNDS else None


def _asymp_cs(d: list[float]) -> str | None:
    if len(d) < 2:
        return None
    low, high = asymp_cs_bounds(d)
    if low > 0:
        return "accept"
    if high < 0:
        return "reject"
    return "inconclusive" if len(d) == MAX_ROUNDS else None


RULES: dict[str, Rule] = {
    "fixed_t6": _looks((6,), t_p_greater),
    "fixed_t12": _looks((12,), t_p_greater),
    "fixed_wilcoxon12": _looks((12,), wilcoxon_p_greater),
    "peek_t": _peek_t,
    "looks_t": _looks((4, 8, 16), t_p_greater),
    "looks_wilcoxon": _looks((6, 10, 16), wilcoxon_p_greater),
    "asymp_cs": _asymp_cs,
}


# Machines: what a measurement is made of, besides the code being measured.


class Machine:
    def __init__(
        self,
        rng: random.Random,
        noise: str = "normal",
        drift: float = 0.0,
        period: int = 0,
        amplitude: float = 0.0,
        warm: float = 0.0,
        outlier_rate: float = 0.0,
    ) -> None:
        self.rng = rng
        self.noise = noise
        self.drift = drift
        self.period = period
        self.amplitude = amplitude
        self.warm = warm
        self.outlier_rate = outlier_rate
        self.clock = 0

    def run(self, quality: float, position: int) -> float:
        """One measurement of code whose true metric is `quality` (lower is better)."""
        rng = self.rng
        if self.noise == "heavy":
            # Student's t with 3 degrees of freedom, scaled to unit variance.
            z = rng.gauss(0, 1)
            chi2 = sum(rng.gauss(0, 1) ** 2 for _ in range(3))
            e = z / math.sqrt(chi2 / 3) / math.sqrt(3)
        else:
            e = rng.gauss(0, 1)
        value = quality + e + self.drift * self.clock
        if self.period:
            value += self.amplitude * math.sin(2 * math.pi * (self.clock + 0.5) / self.period)
        if position > 0:
            value -= self.warm  # a run after another one finds caches warm
        if rng.random() < self.outlier_rate:
            value += 6.0
        self.clock += 1
        return value


MACHINES: dict[str, dict[str, object]] = {
    "normal": {},
    "heavy_tails": {"noise": "heavy"},
    "outliers": {"outlier_rate": 0.05},
    "drift": {"drift": 0.05},
    "periodic": {"period": 2, "amplitude": 1.0},
    "warm_cache": {"warm": 0.5},
}


def judge(
    machine: Machine, effect: float, rule: Rule, randomized: bool, limit: int = MAX_ROUNDS
) -> tuple[str, list[float]]:
    """Measure A (quality 0) against B (quality -effect) until the rule decides."""
    d: list[float] = []
    verdict: str | None = None
    while verdict is None and len(d) < limit:
        order = ["A", "B"]
        if randomized:
            machine.rng.shuffle(order)
        values = {}
        for position, which in enumerate(order):
            values[which] = machine.run(0.0 if which == "A" else -effect, position)
        d.append(values["A"] - values["B"])
        verdict = rule(d)
    return verdict or "inconclusive", d


def part1(reps: int) -> list[dict[str, object]]:
    rows = []
    cells = [
        (rule, machine, effect, True)
        for rule in RULES
        for machine in MACHINES
        for effect in (0.0, 0.5, 1.0)
    ] + [
        (rule, machine, 0.0, False)
        for rule in ("fixed_t12", "fixed_wilcoxon12")
        for machine in ("normal", "periodic", "warm_cache")
    ]
    for rule_name, machine_name, effect, randomized in cells:
        rng = random.Random(f"{rule_name}/{machine_name}/{effect}/{randomized}")
        tally = {"accept": 0, "reject": 0, "inconclusive": 0}
        rounds = 0
        for _ in range(reps):
            machine = Machine(rng, **MACHINES[machine_name])  # type: ignore[arg-type]
            verdict, d = judge(machine, effect, RULES[rule_name], randomized)
            tally[verdict] += 1
            rounds += len(d)
        rows.append(
            {
                "rule": rule_name,
                "machine": machine_name,
                "effect": effect,
                "order": "randomized" if randomized else "fixed A then B",
                "accept": tally["accept"] / reps,
                "reject": tally["reject"] / reps,
                "inconclusive": tally["inconclusive"] / reps,
                "mean_rounds": rounds / reps,
            }
        )
    return rows


# Part 2: a session of submissions.


def _idea(rng: random.Random) -> float:
    draw = rng.random()
    if draw < 0.60:
        return 0.0  # does nothing
    if draw < 0.85:
        return -1.0  # makes things worse
    return 0.5  # a small real gain, half a standard deviation


def session(rng: random.Random, rule: Rule, policy: str, ideas: int = 40) -> dict[str, float]:
    machine = Machine(rng, drift=0.02)
    true_total = 0.0
    decided_sum = 0.0
    fresh_sum = 0.0
    submissions = accepts = false_accepts = harmful_accepts = 0
    for _ in range(ideas):
        effect = _idea(rng)
        for attempt in range(3):
            submissions += 1
            verdict, d = judge(machine, effect, rule, randomized=True)
            if verdict == "accept":
                accepts += 1
                false_accepts += effect <= 0
                harmful_accepts += effect < 0
                true_total += effect
                decided_sum += statistics.fmean(d)
                _, fresh = judge(machine, effect, lambda _: None, randomized=True, limit=4)
                fresh_sum += statistics.fmean(fresh)
                break
            if policy == "once" or attempt == 2:
                break
            if policy == "retry_inconclusive" and verdict != "inconclusive":
                break
            if policy == "retry_positive" and statistics.fmean(d) <= 0:
                break
    _, audit = judge(machine, true_total, lambda _: None, randomized=True, limit=30)
    audit_mean = statistics.fmean(audit)
    audit_half = 2.045 * statistics.stdev(audit) / math.sqrt(len(audit))  # t(29), 95%
    return {
        "submissions": submissions,
        "accepts": accepts,
        "false_accepts": false_accepts,
        "harmful_accepts": harmful_accepts,
        "true_total": true_total,
        "credited_deciding": decided_sum,
        "credited_fresh": fresh_sum,
        "audit": audit_mean,
        "audit_covers": float(audit_mean - audit_half <= true_total <= audit_mean + audit_half),
    }


def part2(reps: int, rule_name: str) -> list[dict[str, object]]:
    rows = []
    for policy in ("once", "retry_inconclusive", "retry_positive"):
        rng = random.Random(f"session/{rule_name}/{policy}")
        results = [session(rng, RULES[rule_name], policy) for _ in range(reps)]
        row: dict[str, object] = {"rule": rule_name, "policy": policy}
        for key in results[0]:
            row[key] = statistics.fmean(r[key] for r in results)
        rows.append(row)
    return rows


def main() -> None:
    reps = int(sys.argv[1]) if len(sys.argv) > 1 else 2000
    out = {"reps": reps, "alpha": ALPHA, "part1": part1(reps)}
    out["part2"] = part2(max(reps // 4, 50), "fixed_t12") + part2(
        max(reps // 4, 50), "fixed_wilcoxon12"
    )
    (HERE / "raw_results.json").write_text(json.dumps(out, indent=1) + "\n")
    for row in out["part1"]:
        print(
            f"{row['rule']:15} {row['machine']:12} effect {row['effect']:.1f} "
            f"{row['order']:15} accept {row['accept']:.3f} reject {row['reject']:.3f} "
            f"inconclusive {row['inconclusive']:.3f} rounds {row['mean_rounds']:.1f}"
        )
    for row in out["part2"]:
        print(row)


if __name__ == "__main__":
    main()
