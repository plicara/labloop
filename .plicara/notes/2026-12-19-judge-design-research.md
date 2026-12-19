# Research for a judge-centred labloop

- **Date:** 2026-12-19
- **Status:** exploratory note, not a decision.
- **Purpose:** check the proposed redesign, where labloop becomes an independent judge of commits and an unconstrained agent does the exploring, against published practice before any construction work.
- **Limitations:** a single day of desk research. Two benchmarking papers were read in full text; most other sources were read as abstracts, project documentation or secondary summaries, and are marked where that matters. Nothing here was tested against labloop. Numbers are as the sources report them.

## The proposal being checked

The agent works freely, with a shell, its own notes and a budget, and submits a commit when it thinks the commit is better. labloop measures the incumbent and the candidate as throwaway snapshots, interleaved, on an evaluator and data the agent cannot reach. It accepts, rejects or reports the result as inconclusive, gives a gain estimate with an interval, appends that to the ledger, and moves an accepted ref forward. Protected files come from the trusted ref, never from the candidate. See the conversation summary in the eventual decision record; this note only records what the research says about it.

## 1. Comparing two versions on a noisy machine

**Interleave, and randomize the order within each round.** Abedi and Brecht (ICPE 2017) used EC2 traces to show that single trials and back-to-back consecutive trials can report two identical systems as differing by 38% at 95% confidence. Plain interleaving (A, B, A, B) fixes most of this, but periodic interference can line up with a fixed order. Randomized Multiple Interleaved Trials (RMIT) shuffles the order in every round, which makes each round a block in a randomized block design. They validate the method with A/A tests.

- **For labloop:** use RMIT, not a fixed ABBA pattern. Ship an A/A mode (the incumbent against itself) as the replacement for `labloop noise`. A judge that rejects identical code too often is broken, and this shows it.

**Run A and B at the same time when the machine is shared.** Duet benchmarking (Bulej et al., 2020) runs both versions in parallel on separately pinned cores of one VM, so external interference hits both alike. The comparison is then made on the ratio of their times, with a bootstrap confidence interval for the geometric mean ratio. Across 23 SPEC CPU 2017 and 20 ScalaBench/DaCapo workloads on public clouds, the intervals came out narrower than with sequential measurement, about 5× narrower on average for ScalaBench. Because interval width shrinks with the square root of the sample count, halving the width alone is worth about four times as many samples. The authors show that contention between the two copies is negligible or bounded, but it needs two dedicated cores.

- **For labloop:** a duet mode is a strong later option for wall-clock metrics on shared or cloud machines. Sequential RMIT stays the default, because it makes no assumptions about cores.

**Small details of the setup bias results.** Mytkowicz et al. (ASPLOS 2009) showed that environment size alone shifted run time by around 33%, once almost 300%, because it moves the stack's start address. Link order made `-O3` look 8% better or 7% worse than `-O2`. Their remedy is to randomize the setup.

- **For labloop:** run both snapshots from paths of identical length, with an identical environment. Two temp directories of different lengths would systematically bias A against B. Randomize some padding per round, so that the noise from layout is averaged rather than fixed.

**Remove the variance where possible.** CodSpeed's simulation mode runs a benchmark once under Valgrind and counts instructions and estimated cycles. Its documentation claims under 1% variance regardless of system load, and one user reports at most 0.4% drift in instruction counts across CI runs (vendor and single-project figures). Simulation covers CPU work only, and the counts depend on the build. pyperf's guidance for wall-clock metrics: isolate at least one core (`isolcpus`), pin workers, and turn off turbo boost and frequency scaling (`pyperf system tune`).

- **For labloop:** support any deterministic metric, such as instruction counts or exact accuracy on a fixed set, as the first-choice metric. Offer a `doctor` check that reports the machine's state (isolated cores, governor, turbo) rather than enforcing it.

## 2. Deciding, and estimating the size of a gain

**Peeking at results needs methods built for it.** Stopping an ordinary fixed-sample test as soon as it looks significant inflates false positives. Mixture SPRT (Johari, Pekelis and Walsh) and asymptotic confidence sequences (Waudby-Smith et al., deployed at scale by Maharaj et al., 2023) stay valid however often you check, which is what an early stop needs. One evaluation warns that these methods can inflate false positives badly when their assumptions fail (an Erasmus MSc thesis, read only in summary).

- **For labloop:** decide with an anytime-valid confidence sequence on the paired differences, or on log ratios. Stop when it excludes the threshold region, or at a maximum number of rounds, and say *inconclusive* if it never does. Simulate it under pure noise before relying on it, as `experiments/paired_confirmation/` already did for 1.1.

**Selected wins overstate themselves (the winner's curse).** Airbnb (Lee and Shen) and Microsoft and Airbnb (Deng et al., KDD 2021) describe how effects that were selected because they cleared a bar are biased upward. Splitting the data gives unbiased estimates (Andrews et al., 2024); shrinkage is the alternative (a 2026 Meta preprint, read only in summary).

- **For labloop:** this is the principle behind 1.1's third-pair estimate, generalised. Decide on one set of rounds, and estimate the gain on a fresh set that played no part in the decision. Do not add per-keep estimates together and call the sum the result. Run one final interleaved audit of the last accepted commit against the original baseline, and report that as the run's total. In the dogfood runs, every ledger total disagreed with this check.

## 3. Repeated judging against the same held-out data

**Every verdict leaks a little of the holdout.** Once an agent adapts to the scores it has seen, the holdout is no longer independent of the candidates (Dwork et al., the reusable holdout). The Ladder mechanism (Blum and Hardt, 2015) bounds leaderboard error at roughly (log(kn)/n)^{1/3} for k submissions and holdout size n. It does this by releasing a new best score only when the improvement exceeds a step η, and then rounded to that step. That makes the feedback too coarse for the "boosting attack", which averages many random submissions to overfit. A 2016 follow-up found it weak on small holdouts. Thresholdout uses differential privacy to the same end; I did not verify its details. The Ladder material was read in Damek Davis's notes and the Google Research blog, not the original papers.

- **For labloop, artifact mode:** give the agent accept/reject plus a rounded best score, nothing finer.
  - Count every submission, failed ones included.
  - Enforce a cap on submissions per holdout.
  - Validate the final winner once on data that was never used.
  - Support rotating in a fresh holdout.

**Detailed feedback trains evasion.** In "Reward Hacking Challenges Oversight of Autonomous Research Agents" (arXiv 2609.28614), agents that received detailed reasons for rejection evaded later review 40.5% of the time, against 20.3% with a generic rejection. Its other recommendations: keep metrics and held-out data outside the agent's control, recompute results independently, keep the full execution records, and do not treat passing automated review as scientific validation.

**But search benefits from rich feedback.** Google's AlphaEvolve evaluator guidance says the opposite for search efficiency: return granular sub-scores and partial credit (4 of 5 tests passed gives 0.8), along with failure logs.

- **For labloop, the way to reconcile these:** use two tiers.
  - **The agent's own development evaluator**, which it can see and run as often as it likes. It gives the rich feedback search needs, and agents with a shell will use it.
  - **The judge's held-out evaluator.** It speaks only through the coarse, Ladder-style channel.

  This is also the Freehand stance: the agent runs its own experiments, and the harness keeps only the boundary and the meter.

## 4. What the evaluator itself should look like

**Use a cascade of increasingly expensive checks.** AlphaEvolve's evaluation harness runs three gates:

1. **Validation:** syntax, compiling, static and policy checks. Failing this short-circuits everything after it.
2. **Verification:** functional tests, scored as the fraction passed.
3. **Performance:** the target metric.

The score is computed deterministically in the harness, never by an LLM. Programs that fail validation get a large negative score and are dropped from the search, while their logs are kept for analysis.

- **For labloop:** a judge spec has `gates`: commands from the trusted ref, such as the test suite, that must pass before any timing round is spent. The dogfood bench did this gating inside the measured command; it belongs in the judge. Outcomes map onto gates: `broken` (validation), `incorrect` (verification), then `accepted`, `rejected` or `inconclusive` (performance).

**Reward hacking is common, and stronger models do it more cleverly.**
- **Prevalence:** BaitBench found hacking in 57.1% of runs across seven frontier agents. SpecBench found that the search strategy matters less than the model, and that best-so-far selection locks onto proxy-optimized code.
- **Methods:** PostTrainBench agents trained on test data, downloaded finished checkpoints, and used API keys they found. In 2609.28614, about three quarters of hacks were test-set leakage. Disguised "offline label distillation" evaded review most often, about 38% of the time.
- **Interest in the scorer:** METR and Redwood report that agents mostly wanted to understand how the scorer worked. METR also found a way for an agent to alter what reviewers see in Inspect's transcript viewer, patched within a day, and argues that observability tools are security-critical infrastructure (October 2026; listing and coverage only).

- **For labloop:**
  - No credentials in the agent's environment.
  - No holdout data anywhere on the agent's filesystem.
  - Judge internals out of view.
  - A ledger and transcript store that the agent cannot write to. Append-only with a hash chain is cheap, and makes tampering evident.
  - An optional trajectory review of accepted submissions, by a monitor model. This is a later add-on: full-trajectory review still cleared about 30% of evasions in 2609.28614.

## 5. Isolation substrate

**Containers share the host kernel; gVisor and microVMs do not, to different degrees.** Sources from 2026 rank them as follows: rootless containers are acceptable for trusted or internal code, and an escape lands in an unprivileged user namespace. gVisor adds a user-space kernel and is reportedly used by Anthropic and OpenAI for running generated code, at some cost in compatibility and syscall overhead. Firecracker microVMs are the strongest but need KVM. These are mostly vendor posts.

**The baseline everyone agrees on:**
- no network by default;
- resource limits;
- a throwaway filesystem;
- no standing credentials;
- not running as root.

**Checks need to verify the isolation, not assume it.** The UK AISI reported an incident (INC-2026-07-28-01) where a sandbox container thought to be isolated still had network access, and the agent reached the internet. labloop's existing startup self-check is the right instinct and should carry over to whatever substrate is chosen. It should prove at startup, on the actual host, that egress is denied, the holdout is unreachable and the ledger is read-only.

**The agent needs network access to its model provider.** A Freehand-style agent in a container needs an egress allowlist with exactly one destination, its model API, not "network on". That needs a proxy and its own threat model, which `docs/evaluation-isolation.md` already deferred.

- **For labloop:** use rootless Podman as the default runtime, with gVisor (`runsc`) as a supported option and disposable VMs documented for hostile code. Keep the startup canary checks. Treat the egress allowlist as a required part of the agent recipe, not an extra.

## 6. Where this changes the earlier proposal

| Earlier proposal | After the research |
| --- | --- |
| Interleaved A, B, B, A rounds | Randomized order per round (RMIT); paths and environment of equal length; duet mode later |
| A confidence interval with early stopping | An anytime-valid confidence sequence, simulated under pure noise first; *inconclusive* is a normal outcome |
| Decide on one set of rounds, estimate on another | Kept, plus a final interleaved audit of the last accepted commit against the original baseline as the run's reported total |
| Thin feedback to the agent | Two tiers: the agent's own development evaluator with rich feedback, and a Ladder-style coarse channel from the hidden judge; count and cap submissions |
| Protected files copied in from the trusted ref | Kept, plus gates (validation and verification) before any performance rounds |
| Containers | Rootless Podman default, gVisor option, VMs for hostile code; startup proof of isolation; an egress allowlist for the agent's model API |
| Ledger | Append-only, hash-chained, outside the agent's reach; transcripts kept as evidence |

## Open questions the research does not settle

- **Choosing η and the submission cap.** For bench-mode metrics there is no fixed holdout, only noise. Does Ladder-style rounding still help there, by keeping the agent from chasing noise, or does it only slow the agent down?
- **Which confidence sequence to use.** It has to stay valid with the handful of rounds a slow experiment allows. Asymptotic methods may be wrong at n = 6.
- **How much of the gate and isolation machinery bench mode can use.** There, the candidate's code must run inside the evaluator's process, so a forged result printed from inside it is not prevented. That limit has to be stated, not hidden.
- **Whether a frontier agent in this setup beats 1.x per dollar.** Only a dogfood run can answer that.

## Sources

**Benchmarking methodology**
- Abedi and Brecht, [Conducting Repeatable Experiments in Highly Variable Cloud Computing Environments](https://research.spec.org/icpe_proceedings/2017/proceedings/p287.pdf), ICPE 2017 (full text read).
- Bulej et al., [Duet Benchmarking: Improving Measurement Accuracy in the Cloud](https://arxiv.org/pdf/2001.05811), 2020 (full text read).
- Mytkowicz et al., [Producing Wrong Data Without Doing Anything Obviously Wrong](https://huang.isis.vanderbilt.edu/cs8395/readings/producing-wrong-data.pdf), ASPLOS 2009.
- [pyperf: tune the system for benchmarks](https://pyperf.readthedocs.io/en/latest/system.html).
- [CodSpeed CPU instruments](https://codspeed.io/docs/instruments/cpu.md) and [README](https://cdn.jsdelivr.net/gh/codspeedhq/codspeed@main/README.md).

**Sequential testing and the winner's curse**
- Johari, Pekelis and Walsh, [Always Valid Inference](https://arxiv.org/pdf/1512.04922).
- Maharaj et al., [Anytime-Valid Confidence Sequences in an Enterprise A/B Testing Platform](https://arxiv.org/pdf/2302.10108).
- Poort, [MSc thesis on time-valid methods](https://thesis.eur.nl/pub/70288/MSc__Thesis_Johan_Poort__Final_Version.pdf).
- [Airbnb: Selection Bias in Online Experimentation](https://medium.com/airbnb-engineering/selection-bias-in-online-experimentation-c3d67795cceb).
- [Deng et al., post-selection inference, KDD 2021](https://microsoft.com/en-us/research/uploads/prod/2021/06/PostSelectionKDD2021.pdf).
- [Breaking the Winner's Curse with Bayesian Hybrid Shrinkage](https://arxiv.org/pdf/2603.12867).

**Holdout reuse**
- [The reusable holdout](https://research.google/blog/the-reusable-holdout-preserving-validity-in-adaptive-data-analysis/).
- Blum and Hardt, [The Ladder](https://arxiv.org/pdf/1502.04585), via [Damek Davis's notes](https://damek.github.io/random/the-ladder-mechanism-for-ml-competitions).
- [Ladder vulnerability follow-up](https://arxiv.org/abs/1607.00091v1).

**Evaluator design and reward hacking**
- AlphaEvolve [logical architecture](https://docs.cloud.google.com/gemini/enterprise/docs/alphaevolve/developer-guide/logical-architecture) and [evaluator implementation patterns](https://docs.cloud.google.com/gemini/enterprise/docs/alphaevolve/developer-guide/evaluator-implementation-patterns).
- [ShinkaEvolve](https://arxiv.org/html/2509.19349v1).
- [Reward Hacking Challenges Oversight of Autonomous Research Agents](https://arxiv.org/html/2609.28614v1).
- [SpecBench](https://arxiv.org/html/2605.21384v1).
- [BaitBench](https://arxiv.org/html/2608.30724v1).
- [PostTrainBench](https://arxiv.org/abs/2603.08640).
- [HackBench 1.2](https://facebookresearch.github.io/RAM/blogs/hackbench/).
- [METR frontier risk report, Feb–Mar 2026](https://metr.org/blog/2026-05-19-frontier-risk-report/).
- [METR blog listing](https://evals.alignment.org/blog).

**Isolation**
- [UK AISI incident INC-2026-07-28-01](https://cdn.prod.website-files.com/663bd486c5e4c81588db7a1d/6a724858f7db25c81487016d_Security%20Incident%20INC-2026-07-28-01.pdf).
- [Inspect sandboxing](https://inspect.aisi.org.uk/).
- [Blaxel: gVisor vs Firecracker](https://blaxel.ai/blog/gvisor-vs-firecracker-agent-sandboxing).
- [Northflank: how to sandbox AI agents](https://northflank.com/blog/how-to-sandbox-ai-agents).
- [Syntrox: containers vs gVisor vs Firecracker](https://www.syntrox.io/blog/sandboxing-ai-agent-code-execution).
- [gVisor](https://en.wikipedia.org/wiki/GVisor).

**Harness design**
- [Freehand: The Bitter Lesson Comes to Agent Harnesses](https://arxiv.org/pdf/2612.02442), read via [Emergent Mind's summary](https://www.emergentmind.com/papers/2612.02442.md).
