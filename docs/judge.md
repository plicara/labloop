# The judge (preview)

`labloop judge` is the core of labloop 2.0, as decided in [labloop 2.0 is a judge, not a loop](../.plicara/decisions/2026-12-19-labloop-2-is-a-judge.md). It ships alongside the 1.x commands until 2.0 removes them. This page describes what is built now: bench mode, with each run in a locked-down container.

## The idea

An agent works in its own repository however it likes: its own branches, its own notes, its own shell. When it thinks a commit is better, the judge measures that commit against the incumbent and records whether it is. The judge never edits, reverts or commits in the agent's tree. The incumbent is the last commit the judge accepted, read from the judge's own ledger.

## The spec

The operator writes a JSON spec outside the agent's repository. Relative paths resolve against the spec's directory.

```json
{
  "repo": "../agent-repo",
  "run": "python bench.py",
  "metric": "seconds",
  "goal": "minimize",
  "baseline": "3f2c9e0d4b5a6c7d8e9f0a1b2c3d4e5f6a7b8c9d",
  "protect": ["bench.py", "data/holdout"],
  "inputs": {"data/corpus": "/srv/corpus"},
  "gates": [
    {"name": "syntax", "run": "python -m compileall -q .", "kind": "validation"},
    {"name": "tests", "run": "python -m pytest -q", "kind": "verification"}
  ],
  "rounds": 12,
  "min_effect": 0.0,
  "isolation": "container",
  "container": {"image": "docker.io/library/python:3.12-slim", "runtime": "runsc"}
}
```

| Key | Default | Meaning |
| --- | --- | --- |
| `repo` | required | The agent's git repository. |
| `run` | required | The command that prints the metric, as `key=value` or a JSON line. |
| `metric` | required | The key to read. |
| `goal` | `minimize` | `minimize` or `maximize`. |
| `baseline` | required | Full commit id where the run starts. Names like `main` are refused, because whoever can write the repository can move them. |
| `trusted` | `baseline` | Full commit id whose protected files are used for every measurement. |
| `protect` | `[]` | Paths or globs that define the measurement. They are copied into every snapshot from the trusted commit, so the candidate's own copies never run. A pattern that matches nothing in the trusted commit is refused. |
| `inputs` | `{}` | Paths outside the repository linked into each snapshot, such as data too large to commit. |
| `gates` | `[]` | Commands that must pass in the candidate's snapshot before any timing round. `validation` gates run first; a failure is `broken`. `verification` gates follow; a failure is `incorrect`. |
| `rounds` | 12 | Rounds per judgment, at least 6. Use `labloop calibrate --detect EFFECT` to choose. |
| `estimate_rounds` | 4 | Fresh rounds measured after an accept to estimate its gain. |
| `audit_rounds` | 30 | Rounds for `labloop audit`. |
| `min_effect` | 0 | How much better a candidate must be, in the metric's units. |
| `alpha` | 0.05 | The one-sided significance level. |
| `timeout` | 600 | Seconds each run may take. |
| `ledger` | `judgments.jsonl` | The record. Refused inside the agent's repository. |
| `isolation` | required | `"container"`, or `"none"` to run candidate code on this host. There is no default. |
| `container` | | Under `"isolation": "container"`, the container block below. |

Unknown keys are refused, so a typo cannot silently drop a protection.

The container block:

| Key | Default | Meaning |
| --- | --- | --- |
| `image` | required | The image every run uses. It must contain whatever `run` and the gates need. It is resolved to its content id once per judge, so both sides of a judgment run exactly the same image, and that id is recorded. |
| `engine` | `podman` | `podman` or `docker`. Rootless Podman is the intended default. A rootful Docker daemon means a container escape lands as root. |
| `runtime` | the engine's | The OCI runtime, such as `runsc` for gVisor or `runc`. |
| `memory` | `4g` | The memory limit, or `null`. |
| `cpus` | none | The CPU limit, or `null`. |
| `pids` | 1024 | The process limit, or `null`. |
| `env` | `{}` | The only environment variables runs receive. |

## Commands

```bash
labloop calibrate --spec judge.json --detect 0.05
```

Judges the incumbent against itself, prints the standard deviation of the per-round difference, and recommends a round count that would find the given improvement with 80% power. Identical code should almost never be accepted. If it is accepted more than about once in twenty calibrations, something other than the code is deciding the metric.

```bash
labloop judge HEAD --spec judge.json
```

Judges a commit. The exit status is 0 if it was accepted, 1 if not, 3 if the measurement itself failed, and 2 for bad input. `--json` prints the full record. `--against COMMIT` compares with another commit; the comparison is recorded but never moves the incumbent.

```bash
labloop audit --spec judge.json
```

Measures the incumbent against the baseline directly. This is the run's real total gain. Adding up the gains of individual accepts overstates it.

## How a verdict is reached

1. **Snapshots.** Each side is written from git objects into a throwaway directory. The judge never runs `git archive` or a checkout: both apply smudge filters from the repository's own configuration, which the agent can edit. The trusted protected files and declared inputs are added to each snapshot.
2. **Gates** run in the candidate's snapshot.
3. **Rounds.** Each round runs both sides once, in an order drawn afresh every round. Every run starts from a fresh copy of its snapshot, at the same path and with the same environment, so neither side differs in where it runs from or what an earlier run left behind.
4. **The test.** After the fixed number of rounds, one exact one-sided Wilcoxon signed-rank test on the per-round improvement minus `min_effect` decides:
   - **`accepted`** if p < `alpha`;
   - **`rejected`** if the opposite test is significant, or if every round tied;
   - **`inconclusive`** otherwise.

   There is no early stopping.
5. **The estimate.** An accepted candidate's gain is estimated on `estimate_rounds` fresh rounds, with a 95% interval.

The [simulation](../experiments/judge_statistics/RESULTS.md) measured why each step is there:

- A fixed run order let periodic interference accept identical code every time.
- Checking after every round accepted identical code up to 20% of the time.
- Estimates from the deciding rounds overstated gains about threefold.

**Verdicts:**

- `accepted`, `rejected` and `inconclusive` come from the test.
- `broken`: a validation gate or the candidate's run failed.
- `incorrect`: a verification gate failed.
- `harness_error`: the incumbent's run failed, so the measurement itself is broken.

Every record includes the round-by-round values and orders, the p-values, and the spec it was judged under. `attempt` counts earlier judgments of the same files against the same incumbent: resubmitting a change for fresh measurements is allowed, but it is visible.

## Isolation

Under `"isolation": "container"`, every run and every gate gets a fresh container:

- **No network** (`--network none`).
- **A read-only root filesystem.** Only `/tmp` is writable; Podman's extra writable mounts over `/var/tmp` and `/run` are turned off.
- **No capabilities, and no way to gain new privileges.**
- **A non-root user.** That is the operator's own uid under rootless Podman, or `nobody` when the judge runs as root.
- **The resource limits from the spec.**
- **The snapshot mounted at `/work`**, the same path for both sides.
- **Inputs mounted read-only.**
- **Only the spec's `env`.** The host's environment, where credentials live, never reaches a run. A container left running by a timeout is removed by name.

**A probe proves the isolation before anything is judged.** It runs in a container built exactly as the runs will be, and refuses to judge unless all of these hold from the inside:

- The only network interface is loopback, read from both `/sys/class/net` and `/proc/net/dev`. A probe that can read neither fails, rather than passing on silence.
- The effective capability set is empty.
- The user is not root.
- The root filesystem rejects a write and is mounted `ro`, and so is every input. A failed write alone proves little, because the run user may simply lack permission.
- `/work` is writable.
- The ledger and the agent's repository are not visible.
- The pid, memory and CPU limits are the ones the spec asked for, as the container's own cgroup reports them. Rootless Podman on cgroup v1 prints a warning and ignores every limit; the probe refuses there and names each one.

The proof, with the image's content id, is recorded with every judgment.

**gVisor** (`"runtime": "runsc"`) gives runs their own user-space kernel instead of the host's. It is the recommended runtime for code you do not trust. gVisor does not expose the pid limit inside the sandbox, so the probe cannot prove it. Under gVisor, set `"pids": null` to accept that, and the probe says so if you do not. On hosts where Podman manages cgroups through systemd, rootless Podman may be unable to start `runsc` at all, because creating its cgroup needs an interactive login; GitHub's runners are such hosts. CI therefore runs gVisor under rootful Podman. For hostile code, also judge on a disposable VM.

## The ledger

The ledger is append-only JSONL, and each line carries the SHA-256 of the line before it. An edit, a deletion or a reordering breaks the chain, and the judge refuses to read or extend a broken chain. This makes tampering evident, not impossible: anyone who can write the file can rewrite the whole chain. A ledger recorded under a different metric or goal is refused. `refs/labloop/accepted` in the agent's repository points at the incumbent for convenience. The judge never reads it.

## What it does not do yet

- **Containers share the host's kernel** unless the runtime is gVisor. A kernel exploit escapes a runc or crun container.
- **Under `"isolation": "none"`,** candidate code runs on this host with your permissions, and its inputs are writable links. Judge only code you would run yourself.
- **SELinux hosts** may refuse the bind mounts until they are relabelled; the probe then fails, saying `/work` is not writable. The judge does not relabel your directories.
- **The agent's own environment is not built.** That is a container whose only network access is its model API.
- **The metric can be forged in bench mode.** Code that runs inside the evaluator's own process can print a forged value. The trusted evaluator is what runs, but bench mode cannot separate it from the code it measures. Artifact mode, where the candidate produces predictions and a separate evaluator scores them, is planned.
- **No watch or submit.** The agent, or a script, calls `labloop judge` itself.
- **Submodules are refused**, because their contents are not part of the commit judged.
