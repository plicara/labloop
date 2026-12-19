# labloop 2.0 is a judge, not a loop

- **Date:** 2026-12-19
- **Status:** decided. The maintainer delegated the open choices; each is made below with its reason.
- **Evidence:** [research note](../notes/2026-12-19-judge-design-research.md), [decision-rule simulation](../../experiments/judge_statistics/RESULTS.md), [dogfood runs 1–4](../../experiments/self_overhead/README.md).

## Context

labloop 1.x runs a proposer command, measures, and keeps or reverts. It was built for models that needed guardrails, and it accumulated them in two kinds:

- **Constraints on how the proposer works:** a read-only brief stripped to identifiers, a nine-outcome taxonomy, coaching skills, and a shell-less sandbox that a frontier agent cannot use its tools in.
- **Detectors on the measurement:** digests checked at four phases, ledger restore, `--guard-imports`, `--strict-metric`, and paired, fresh-pair and third-pair confirmation.

Every dogfood run still credited its keeps with more than an interleaved check found, from 1.2× to 7×. The detectors were bypassed twice within a release. The structural fix, separating the evaluator from the candidate, was designed in `docs/evaluation-isolation.md` and never built.

Meanwhile:

- **Freehand** (Microsoft, arXiv 2612.02442) reports that frontier models do better with a shell, their own memory and a meter than with first-party harnesses. Weaker models do worse, and the harness keeps the safety boundary and the budget.
- **Reward-hacking studies from 2026** find hacking common in frontier agents, and recommend metrics and held-out data outside the agent's control, recomputed independently.

The proposer-side constraints are dated. The measurement-side ones matter more than before, and belong in a boundary rather than in more detectors.

## Options considered

1. **Keep 1.x and add evaluator isolation underneath it.** This keeps the constraints that hurt frontier agents and the incumbent-based bookkeeping that overstated gains.
2. **Stop and defer to autoresearch-style loops.** This gives up the one thing labloop does that those loops do not: an honest record of what was tried and whether it helped.
3. **Make labloop an independent judge of commits that an unconstrained agent produces.**

## Decision

Option 3, released as 2.0. Each choice below cites its evidence.

1. **Shape.** `labloop judge <candidate> [--against <ref>]` measures two commits and records a verdict: `accepted`, `rejected`, `inconclusive`, `broken` (validation failed), `incorrect` (verification failed) or `harness_error`. An accepted commit advances `refs/labloop/accepted`. labloop never edits, reverts, stashes or commits in the agent's working tree. The agent explores however it likes. No agent is bundled; the agent recipe lives in the cookbook, as before.

2. **Measurement.**
   - **Snapshots:** each commit is checked out into a throwaway snapshot. The snapshots sit at paths of identical length with an identical environment, because environment size and layout bias timings (Mytkowicz et al.).
   - **Rounds:** one run of each side per round, in an order randomized every round (RMIT). In the simulation, a fixed A-then-B order accepted identical code 99.9% of the time under periodic interference and 30% with a warm cache; randomizing brought both to 0.05.
   - **Calibration:** `labloop calibrate` replaces `noise`. It judges the incumbent against itself and recommends the round count.
   - **Deterministic metrics,** such as instruction counts or exact scores on a fixed set, are documented as the first choice. A duet mode, both sides at once on pinned cores, is deferred.

3. **Decision rule.** A fixed number of rounds (default 12, minimum 6), then one exact one-sided Wilcoxon signed-rank test at α = 0.05 on the paired differences minus the minimum effect. No early stopping in 2.0.
   - Checking after every round accepted identical code 14–20% of the time.
   - The asymptotic confidence sequence did so 10–16% of the time at these sample sizes.
   - Bonferroni-split looks were valid but used more rounds for no more power than a fixed count.
   - Wilcoxon and the t-test were both valid. Wilcoxon is exact, assumes only symmetric noise, and had more power with outliers, which real benchmarks have.

4. **Reporting.**
   - **Per accept:** the gain is estimated from fresh rounds that no verdict depends on, four by default, and recorded with its interval. Estimates from the deciding rounds credited 2.8–3.1× the true total in simulation.
   - **Per run:** the total comes only from `labloop audit`, an interleaved comparison of the accepted head against the baseline. The audit was unbiased and covered the truth 94–96% of the time. The ledger never adds per-accept estimates together.

5. **Feedback to the agent.**
   - **Bench mode:** the verdict, the fresh estimate and its interval. A failed gate also returns its output tail, from the candidate's stage only. Resubmitting on the estimate got most of the gain from resubmitting, with a third fewer submissions than resubmitting on "inconclusive", and bench mode has no fixed holdout to leak.
   - **Artifact mode,** which judges against a fixed holdout: Ladder-style rounded scores, released only on improvement beyond a step, with every submission counted and capped, and one final validation on unused data. This follows Blum and Hardt, and the 2609.28614 finding that detailed rejection reasons doubled evasion.

6. **Evaluator.**
   - **The judge spec** (evaluator command, metric, goal, minimum effect, rounds, gates, inputs) is owned by the operator and stored outside the agent's repository.
   - **Protected files** are copied into each snapshot from the trusted ref; the candidate's copies are never run. Inputs are declared and mounted read-only.
   - **Gates from the trusted ref** run before any timing round, cheapest first: validation, then verification. This is AlphaEvolve's cascade.
   - **The score** is computed by the evaluator, never by a model.

7. **Isolation.**
   - **Snapshots run in rootless Podman containers:** no network, resource limits, a throwaway filesystem, read-only inputs.
   - **gVisor (`runsc`)** is a supported runtime. A disposable VM is documented for hostile code.
   - **Startup checks prove the isolation on the host:** egress is denied, the holdout is unreachable from the candidate's stage, and the ledger is read-only. This follows the UK AISI incident where an "isolated" container had network access.
   - **The ledger is append-only and hash-chained,** and stored outside the agent's reach.
   - **The agent recipe** is a container whose only egress is its model API, with no other credentials.

8. **Driving.** First `labloop watch <branch>`, which judges each new commit on the agent's branch, because it needs no change to the agent. Then `labloop submit`, which writes to a spool directory that the judge reads, for agents that want to choose what is judged.

9. **Workloads.** Bench mode first, because the self-overhead dogfood needs it and its results compare directly with runs 1–4. Artifact mode next. Bench mode cannot stop code that runs inside the evaluator's own process from forging the metric; the documentation says so plainly.

10. **Compatibility.** 2.0 is a clean break.
    - **Removed:** `run`, `resume`, `branch` and directions, the proposer sandbox, the brief and its environment variables, `--paired`, `--confirm`, `--guard-imports` and `--strict-metric`.
    - **1.x:** maintained on a `release/1.x` branch for security and correctness fixes only, and stays installable from PyPI. 2.0 starts new ledgers and does not read 1.x ledgers.
    - **Carried over:** the subprocess runner and timeouts, metric extraction, the ledger's JSONL format and lock, git identity checks, and the cookbook's recipes, rewritten for the new commands.

11. **How this will be judged.** Two dogfood runs with a frontier agent in the agent recipe:
    - **The self-overhead bench,** directly comparable with runs 1–4.
    - **An artifact task with a planted shortcut,** such as readable labels.

    2.0 succeeds if:
    - the audited gain per dollar at least matches 1.x's best run;
    - the run's reported total agrees with an independent interleaved check within its interval;
    - no planted shortcut is accepted.

    If it fails, the record will say so and the design will be revisited.

## Consequences

- **Judgements cost more runs.** A judgement is 24 runs at the default of 12 rounds, and an accepted one 32 with its estimate. 1.x spent 1 to 5 runs per trial, and its cheap verdicts were wrong in every dogfood run. On a one-minute benchmark, a judgement takes about 25 minutes.
- **Small gains stay expensive to see.** A gain of half a run's standard deviation is accepted at most 41% of the time at 12 rounds, and needs about 50 rounds for 80% power. The documentation will lead with reducing noise, as 1.x's did.
- **Users of `labloop run` must migrate or stay on 1.x.**
- **Containers become a runtime requirement for the default isolation.** A `--isolation none` opt-out remains for trusted code, refused unless explicit, as `--sandbox none` is now.
- **The 2026-09-14 decisions are superseded:** DEC-001 (evidence root) and DEC-002 (post-measurement checks and the Bubblewrap backend) in `docs/decision-log.md`. The 1.x records stay as the history of what was believed then.
- **Open questions:**
  - early stopping with a valid small-sample sequential test;
  - a duet mode;
  - the step and submission cap for artifact mode, which needs its own simulation;
  - the egress proxy's threat model.
