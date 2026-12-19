# Which decision rule should the judge use?

**Question.** The planned `labloop judge` measures an incumbent and a candidate in rounds and says accepted, rejected or inconclusive. The [research note](../../.plicara/notes/2026-12-19-judge-design-research.md) left two questions open:

- **Which rule stays valid at the handful of rounds a slow experiment allows?**
- **What should the judge report to the agent and in the ledger, given that agents resubmit?**

**Method.** [`simulate.py`](simulate.py) is a pure simulation; the judge does not exist yet. A machine produces each measurement from the code's true metric plus noise, and can add the following:

- heavy-tailed noise (Student's t with 3 degrees of freedom);
- 5% outliers of +6 standard deviations;
- slow drift;
- interference with a period of two runs;
- a warm-cache effect that makes the second run of each round faster.

Effects are in units of one run's standard deviation. Every rule is one-sided at α = 0.05 on paired differences, with 2,000 judgements per cell, and the run is seeded and reproduces exactly. Monte Carlo standard error on a rate of 0.05 is about 0.005. Raw numbers are in [`raw_results.json`](raw_results.json).

```bash
python3 experiments/judge_statistics/simulate.py 2000
```

## Part 1: the rule, with the order randomized every round

False-accept rate with no true effect (target at most 0.05), with mean rounds used in brackets:

| Rule | Normal | Heavy tails | Outliers | Drift | Periodic | Warm cache |
| --- | --- | --- | --- | --- | --- | --- |
| `fixed_t12` | 0.051 (12) | 0.054 (12) | 0.045 (12) | 0.047 (12) | 0.049 (12) | 0.052 (12) |
| `fixed_wilcoxon12` | 0.042 (12) | 0.047 (12) | 0.046 (12) | 0.043 (12) | 0.048 (12) | 0.051 (12) |
| `looks_t` (4, 8, 16) | 0.038 (15.4) | 0.033 (15.6) | 0.026 (15.6) | 0.040 (15.3) | 0.051 (15.1) | 0.043 (15.4) |
| `looks_wilcoxon` (6, 10, 16) | 0.031 (15.6) | 0.029 (15.6) | 0.037 (15.6) | 0.029 (15.6) | 0.041 (15.5) | 0.031 (15.6) |
| `asymp_cs` | **0.126** (12.6) | **0.103** (13.2) | **0.119** (13.0) | **0.138** (12.4) | **0.157** (12.0) | **0.130** (12.6) |
| `peek_t` | **0.204** (12.5) | **0.161** (13.0) | **0.136** (13.4) | **0.182** (12.7) | **0.186** (12.2) | **0.184** (12.5) |

Accept rate for a true gain of one standard deviation (power):

| Rule | Normal | Heavy tails | Outliers | Drift | Periodic | Warm cache |
| --- | --- | --- | --- | --- | --- | --- |
| `fixed_t12` | 0.747 | 0.811 | 0.474 | 0.738 | 0.345 | 0.698 |
| `fixed_wilcoxon12` | 0.714 | 0.844 | 0.519 | 0.690 | 0.309 | 0.666 |
| `looks_t` | 0.713 (12.5) | 0.829 (11.2) | 0.439 (13.7) | 0.726 (12.6) | 0.308 (14.5) | 0.671 (12.9) |
| `looks_wilcoxon` | 0.676 (12.8) | 0.829 (11.2) | 0.502 (13.5) | 0.697 (12.7) | 0.248 (15.0) | 0.623 (13.1) |

For a gain of half a standard deviation, every valid rule accepted only 10–41% of the time.

## Part 1, the order

False-accept rate with no true effect, fixed A-then-B order against an order randomized every round:

| Rule | Machine | Fixed order | Randomized |
| --- | --- | --- | --- |
| `fixed_t12` | normal | 0.049 | 0.051 |
| `fixed_t12` | periodic | **0.9995** | 0.049 |
| `fixed_t12` | warm cache | **0.309** | 0.052 |
| `fixed_wilcoxon12` | normal | 0.042 | 0.042 |
| `fixed_wilcoxon12` | periodic | **0.9975** | 0.048 |
| `fixed_wilcoxon12` | warm cache | **0.3045** | 0.051 |

## Part 2: a session of 40 ideas

Of the 40 ideas, 60% do nothing, 25% make things worse by one standard deviation, and 15% help by half a standard deviation. The machine drifts slowly, and every judgement is followed by four fresh rounds that no verdict depends on. 500 sessions per row. Policies:

- **once:** submit each idea one time.
- **retry inconclusive:** resubmit up to twice while the verdict is inconclusive, which needs only coarse feedback.
- **retry positive:** resubmit up to twice while the point estimate is positive, which needs the estimate.

| Rule | Policy | Submissions | Accepts | Accepts of null changes | Accepts of harmful changes | True total gain | Sum of deciding estimates | Sum of fresh estimates | Final audit (95% coverage) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `fixed_t12` | once | 40 | 2.95 | 1.14 | 0 | 0.91 | 2.61 | 0.94 | 0.90 (0.95) |
| `fixed_t12` | retry inconclusive | 91.1 | 7.44 | 3.28 | 0 | 2.08 | 6.46 | 2.16 | 2.06 (0.96) |
| `fixed_t12` | retry positive | 61.0 | 5.70 | 2.08 | 0 | 1.81 | 5.03 | 1.79 | 1.83 (0.94) |
| `fixed_wilcoxon12` | once | 40 | 2.91 | 1.20 | 0 | 0.85 | 2.56 | 0.89 | 0.85 (0.95) |
| `fixed_wilcoxon12` | retry inconclusive | 92.6 | 6.82 | 2.96 | 0 | 1.93 | 6.01 | 1.94 | 1.92 (0.94) |
| `fixed_wilcoxon12` | retry positive | 61.7 | 5.04 | 1.77 | 0 | 1.63 | 4.48 | 1.59 | 1.64 (0.96) |

## Reading

- **Checking after every round is invalid, and so is the asymptotic confidence sequence at these sample sizes.** Peeking at an ordinary t-test accepted identical code 14–20% of the time. The confidence sequence, which is built for exactly this, accepted it 10–16% of the time: its guarantee is asymptotic, and 16 rounds is not asymptotic. Neither is usable here.
- **A fixed number of rounds and one test is valid and has the most power.**
  - Fixed 12-round tests stayed within Monte Carlo error of 0.05 on every machine, heavy tails and outliers included.
  - Early stopping with three Bonferroni-split looks was valid but used about 15 rounds on average to reach no more power than 12 fixed rounds, so it buys nothing at these effect sizes.
- **The t-test and Wilcoxon are close.**
  - Wilcoxon is exact and assumes only symmetric noise, which randomizing the order provides under the null.
  - It had more power with outliers (0.519 against 0.474) and heavy tails, and less under periodic interference (0.309 against 0.345).
  - Outliers are the common case in real benchmarks (GC pauses, a noisy neighbour), and exactness matters at small n, so Wilcoxon is the better default.
- **The order must be randomized.** With a fixed A-then-B order, interference with a period of two runs made every judgement of identical code an accept. A warm cache made about 30% of them one. Randomizing the order per round brought both back to 0.05.
- **Estimates from the deciding rounds overstate the gain, as in the dogfood runs.** Summed over a session, they credited 2.8–3.1× the true total gain. Estimates from four fresh rounds after each verdict, and the single final audit, were unbiased, and the audit's interval covered the truth 94–96% of the time.
- **Feedback.** Resubmitting doubled the true gain. Doing it on the estimate (retry positive) got most of that with a third fewer submissions and fewer accepts of null changes than resubmitting on "inconclusive" alone. Bench mode has no fixed holdout to leak, so coarse Ladder-style feedback would only make the agent spend its retries worse. Returning the fresh estimate is better there.
- **The cost of resubmitting is churn, not damage.** No harmful change was accepted in any session. The extra accepts were changes that did nothing.
- **Small gains are expensive to see.** A real gain of half a standard deviation is accepted at most 41% of the time at 12 rounds. A normal-approximation power calculation puts 80% power at about 50 rounds. Reducing the noise is worth more than any rule.

## Limitations

- The machines are models: real interference is messier, and only one effect structure was simulated per scenario.
- Effects are additive and do not interact.
- The agent policies are crude stand-ins for an agent's judgement.
- The power figure for small gains is from a normal approximation, not simulated.
- The rules are one-sided tests against zero. With a minimum effect δ, the same tests apply to the differences minus δ, and their validity at the boundary was not separately simulated.
