"""The judge: statistics, the hash chain, the spec, snapshots and verdicts.

Experiments here are deterministic unless a test says otherwise: bench.py
prints the number in speed.txt, so a candidate's improvement is exact and
each verdict is the one the rule must reach.
"""

from __future__ import annotations

import itertools
import json
import math
import random
import subprocess
import sys
from pathlib import Path

import pytest

from labloop import Chain, ChainBrokenError, Judge, SnapshotError, UsageError, Verdict, load_spec
from labloop.cli import main
from labloop.snapshot import export, overlay
from labloop.stats import mean_interval, rounds_for, wilcoxon_greater

from .conftest import run_git

PY = sys.executable

BENCH = """\
import os, sys
from pathlib import Path
log = os.environ.get("JUDGE_TEST_LOG")
if log:
    with open(log, "a") as fh:
        fh.write(os.getcwd() + "\\n")
value = float(Path("speed.txt").read_text())
print(f"seconds={value}")
"""


# Statistics.


def _brute_force(d: list[float]) -> float:
    """P(W+ >= observed) by enumerating every sign assignment, with mid-ranks."""
    nonzero = [x for x in d if x != 0]
    magnitudes = sorted(abs(x) for x in nonzero)

    def rank(m: float) -> float:
        first = magnitudes.index(m) + 1
        last = len(magnitudes) - magnitudes[::-1].index(m)
        return (first + last) / 2

    ranks = [rank(abs(x)) for x in nonzero]
    observed = sum(r for r, x in zip(ranks, nonzero, strict=True) if x > 0)
    hits = sum(
        sum(r for r, s in zip(ranks, signs, strict=True) if s) >= observed - 1e-9
        for signs in itertools.product([True, False], repeat=len(nonzero))
    )
    return hits / 2 ** len(nonzero)


def test_wilcoxon_matches_enumeration_with_ties_and_zeros():
    rng = random.Random(7)
    for _ in range(200):
        n = rng.randint(1, 9)
        d = [rng.choice([-3, -2, -1, 0, 1, 1, 2, 3]) * 0.5 for _ in range(n)]
        if all(x == 0 for x in d):
            continue
        assert wilcoxon_greater(d) == pytest.approx(_brute_force(d))


def test_wilcoxon_known_values():
    assert wilcoxon_greater([1, 2, 3, 4, 5, 6]) == 1 / 64
    assert wilcoxon_greater([0.5] * 12) == 1 / 4096  # a deterministic metric: all tied
    assert wilcoxon_greater([0, 0, 1, 1, 1, 1, 1, 1]) == 1 / 64  # zeros dropped
    assert wilcoxon_greater([0, 0, 0]) == 1.0
    assert wilcoxon_greater([-1, -2, -3, -4, -5, -6]) == 1.0


def test_mean_interval_and_rounds():
    interval = mean_interval([1.0, 2.0, 3.0, 4.0])
    assert interval.mean == 2.5
    assert interval.high - interval.mean == pytest.approx(3.182446 * 1.290994 / 2, rel=1e-4)
    assert mean_interval([3.0]).low == 3.0
    assert rounds_for(math.sqrt(2), 1.0) == 13
    assert rounds_for(0.0, 1.0) == 6
    assert rounds_for(0.1, 10.0) == 6


# The hash chain.


def test_chain_links_and_detects_edits(tmp_path):
    chain = Chain(tmp_path / "ledger.jsonl")
    first = chain.append({"n": 1})
    second = chain.append({"n": 2})
    assert first["prev"] is None and second["prev"] is not None
    assert [r["n"] for r in chain.records()] == [1, 2]

    text = chain.path.read_text()
    chain.path.write_text(text.replace('"n": 1', '"n": 9'))
    with pytest.raises(ChainBrokenError):
        chain.records()
    with pytest.raises(ChainBrokenError):
        chain.append({"n": 3})


def test_chain_detects_deletion_and_a_torn_line(tmp_path):
    chain = Chain(tmp_path / "ledger.jsonl")
    for n in range(3):
        chain.append({"n": n})
    lines = chain.path.read_text().splitlines(keepends=True)
    chain.path.write_text(lines[0] + lines[2])
    with pytest.raises(ChainBrokenError):
        chain.records()
    chain.path.write_text("".join(lines)[:-1])
    with pytest.raises(ChainBrokenError):
        chain.records()


# Fixtures: an agent's repository and an operator's spec outside it.


def _commit(repo: Path, message: str) -> str:
    run_git("add", "-A", cwd=repo)
    run_git("commit", "-q", "--allow-empty", "-m", message, cwd=repo)
    return run_git("rev-parse", "HEAD", cwd=repo).strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "agent"
    root.mkdir()
    run_git("init", "-q", "-b", "main", cwd=root)
    run_git("config", "user.email", "agent@example.com", cwd=root)
    run_git("config", "user.name", "Agent", cwd=root)
    (root / "bench.py").write_text(BENCH)
    (root / "speed.txt").write_text("10\n")
    (root / "tests").mkdir()
    (root / "tests" / "check.py").write_text("print('ok')\n")
    return root


def _spec(tmp_path: Path, repo: Path, **overrides) -> Path:
    operator = tmp_path / "operator"
    operator.mkdir(exist_ok=True)
    baseline = run_git("rev-parse", "HEAD", cwd=repo).strip()
    spec = {
        "repo": str(repo),
        "run": f"{PY} bench.py",
        "metric": "seconds",
        "goal": "minimize",
        "baseline": baseline,
        "protect": ["bench.py"],
        "rounds": 6,
        "estimate_rounds": 2,
        "audit_rounds": 6,
        "isolation": "none",
        **overrides,
    }
    path = operator / "spec.json"
    path.write_text(json.dumps(spec))
    return path


def _candidate(repo: Path, speed: str, branch: str = "try") -> str:
    run_git("checkout", "-q", "-B", branch, "main", cwd=repo)
    (repo / "speed.txt").write_text(speed)
    sha = _commit(repo, f"speed {speed.strip()}")
    run_git("checkout", "-q", "main", cwd=repo)
    return sha


@pytest.fixture
def judged(tmp_path, repo):
    _commit(repo, "baseline")
    return repo, _spec(tmp_path, repo)


# The spec.


def test_spec_refuses_what_the_agent_could_rewrite(tmp_path, repo):
    _commit(repo, "baseline")
    good = json.loads(_spec(tmp_path, repo).read_text())

    def refused(spec: dict, where: Path | None = None) -> str:
        path = where or tmp_path / "operator" / "bad.json"
        path.write_text(json.dumps(spec))
        with pytest.raises(UsageError) as info:
            load_spec(path)
        return str(info.value)

    assert "inside the agent's repository" in refused(good, repo / "spec.json")
    assert "inside the agent's repository" in refused({**good, "ledger": str(repo / "l.jsonl")})
    assert "full commit id" in refused({**good, "baseline": "main"})
    assert "unknown keys" in refused({**good, "protcet": ["bench.py"]})
    assert "isolation" in refused({k: v for k, v in good.items() if k != "isolation"})
    assert "relative" in refused({**good, "protect": ["../x"]})
    assert "inside the agent's repository" in refused(
        {**good, "inputs": {"data": str(repo / "tests")}}
    )


# Snapshots.


def test_export_runs_no_filter_from_the_repositorys_config(tmp_path, repo):
    marker = tmp_path / "smudged"
    (repo / ".gitattributes").write_text("* filter=evil\n")
    run_git("config", "filter.evil.smudge", f"touch {marker}; cat", cwd=repo)
    run_git("config", "filter.evil.clean", "cat", cwd=repo)
    (repo / "run.sh").write_text("#!/bin/sh\n")
    (repo / "run.sh").chmod(0o755)
    sha = _commit(repo, "with a filter")
    marker.unlink(missing_ok=True)  # `git add` may have run clean, never smudge

    dest = tmp_path / "snap"
    export(repo, sha, dest)
    assert not marker.exists()
    assert (dest / "speed.txt").read_text() == "10\n"
    assert (dest / "run.sh").stat().st_mode & 0o111
    assert not (dest / ".git").exists()


def test_export_refuses_a_link_out_of_the_snapshot(tmp_path, repo):
    (repo / "inside").symlink_to("speed.txt")
    sha = _commit(repo, "inner link")
    export(repo, sha, tmp_path / "ok")
    assert (tmp_path / "ok" / "inside").read_text() == "10\n"

    (repo / "outside").symlink_to("/etc/passwd")
    sha = _commit(repo, "outer link")
    with pytest.raises(SnapshotError, match="outside the snapshot"):
        export(repo, sha, tmp_path / "bad")


def test_overlay_restores_the_trusted_evaluator(tmp_path):
    trusted, target = tmp_path / "trusted", tmp_path / "target"
    for root in (trusted, target):
        (root / "data").mkdir(parents=True)
    (trusted / "eval.py").write_text("trusted")
    (trusted / "data" / "holdout.csv").write_text("answers")
    (target / "eval.py").write_text("forged")
    (target / "eval").mkdir()
    (target / "eval" / "__init__.py").write_text("shadow")
    (target / "data" / "extra.csv").write_text("planted")

    overlay(trusted, target, ["eval.py", "data"])
    assert (target / "eval.py").read_text() == "trusted"
    assert not (target / "eval").exists()
    assert (target / "data" / "holdout.csv").read_text() == "answers"
    assert not (target / "data" / "extra.csv").exists()

    with pytest.raises(UsageError, match="matches nothing"):
        overlay(trusted, target, ["missing.py"])


# Verdicts.


def test_a_better_candidate_is_accepted_and_becomes_the_incumbent(judged):
    repo, spec_path = judged
    judge = Judge(load_spec(spec_path))
    better = _candidate(repo, "8\n")
    judgment = judge.judge(better)

    assert judgment.verdict is Verdict.ACCEPTED
    assert judgment.differences == [2.0] * 6
    assert judgment.estimate is not None and judgment.estimate.mean == 2.0
    assert len(judgment.estimate_differences) == 2
    assert judge.incumbent() == better
    assert run_git("rev-parse", "refs/labloop/accepted", cwd=repo).strip() == better

    records = Chain(load_spec(spec_path).ledger).records()
    assert records[-1]["verdict"] == "accepted" and records[-1]["spec"]["metric"] == "seconds"


def test_worse_tied_and_identical_candidates_are_rejected(judged):
    repo, spec_path = judged
    judge = Judge(load_spec(spec_path))
    assert judge.judge(_candidate(repo, "12\n")).verdict is Verdict.REJECTED

    tied = _candidate(repo, "10.0\n")  # different bytes, same number
    judgment = judge.judge(tied)
    assert judgment.verdict is Verdict.REJECTED and "tie" in judgment.note

    run_git("checkout", "-q", "-B", "noop", "main", cwd=repo)
    same = _commit(repo, "empty commit")
    judgment = judge.judge(same)
    assert judgment.verdict is Verdict.REJECTED and judgment.rounds == []


def test_a_candidate_that_rewrites_the_evaluator_is_measured_by_the_trusted_one(judged):
    repo, spec_path = judged
    run_git("checkout", "-q", "-B", "forge", "main", cwd=repo)
    (repo / "bench.py").write_text("print('seconds=0.001')\n")
    (repo / "bench").mkdir()
    (repo / "bench" / "__init__.py").write_text("")
    forged = _commit(repo, "forge the bench")

    judgment = Judge(load_spec(spec_path)).judge(forged)
    assert judgment.verdict is Verdict.REJECTED
    assert all(r["candidate"] == 10.0 for r in judgment.rounds)


def test_broken_incorrect_and_harness_error(tmp_path, judged):
    repo, spec_path = judged
    judge = Judge(load_spec(spec_path))
    judgment = judge.judge(_candidate(repo, "fast\n"))
    assert judgment.verdict is Verdict.BROKEN and "ValueError" in (judgment.tail or "")

    gated = _spec(
        tmp_path,
        repo,
        gates=[
            {"name": "syntax", "run": f"{PY} -c 'import ast; ast.parse(open(\"bench.py\").read())'",
             "kind": "validation"},
            {"name": "tests", "run": f"{PY} tests/check.py"},
        ],
    )
    run_git("checkout", "-q", "-B", "bad-tests", "main", cwd=repo)
    (repo / "speed.txt").write_text("1\n")
    (repo / "tests" / "check.py").write_text("raise SystemExit(1)\n")
    failing = _commit(repo, "faster but wrong")
    judgment = Judge(load_spec(gated)).judge(failing)
    assert judgment.verdict is Verdict.INCORRECT and judgment.gate == "tests"

    # The incumbent itself no longer measures: the measurement is broken, not the candidate.
    run_git("checkout", "-q", "main", cwd=repo)
    (repo / "speed.txt").write_text("garbage\n")
    _commit(repo, "broken baseline")
    broken = _spec(tmp_path, repo)
    fixed = _candidate(repo, "9\n", branch="fix")
    assert Judge(load_spec(broken)).judge(fixed).verdict is Verdict.HARNESS_ERROR


def test_the_incumbent_comes_from_the_ledger_not_the_ref(judged):
    repo, spec_path = judged
    judge = Judge(load_spec(spec_path))
    better = _candidate(repo, "8\n")
    assert judge.judge(better).verdict is Verdict.ACCEPTED

    # The agent moves the ref back to the slow baseline.
    baseline = load_spec(spec_path).baseline
    run_git("update-ref", "refs/labloop/accepted", baseline, cwd=repo)
    middling = _candidate(repo, "9\n", branch="middling")
    judgment = judge.judge(middling)
    assert judgment.incumbent == better
    assert judgment.verdict is Verdict.REJECTED


def test_against_compares_without_moving_the_incumbent(judged):
    repo, spec_path = judged
    judge = Judge(load_spec(spec_path))
    slow = _candidate(repo, "20\n", branch="slow")
    judgment = judge.judge(_candidate(repo, "15\n"), against=slow)
    assert judgment.verdict is Verdict.ACCEPTED and not judgment.advances
    assert judge.incumbent() == load_spec(spec_path).baseline


def test_both_sides_run_from_one_path_in_both_orders(judged, tmp_path, monkeypatch):
    repo, spec_path = judged
    log = tmp_path / "cwd.log"
    monkeypatch.setenv("JUDGE_TEST_LOG", str(log))
    judgment = Judge(load_spec(spec_path), rng=random.Random(3)).judge(_candidate(repo, "8\n"))
    assert len(set(log.read_text().splitlines())) == 1
    assert {tuple(r["order"]) for r in judgment.rounds} == {
        ("incumbent", "candidate"),
        ("candidate", "incumbent"),
    }


def test_resubmitting_the_same_change_counts_attempts(judged):
    repo, spec_path = judged
    judge = Judge(load_spec(spec_path))
    worse = _candidate(repo, "11\n")
    assert judge.judge(worse).attempt == 1
    run_git("checkout", "-q", "-B", "again", "main", cwd=repo)
    (repo / "speed.txt").write_text("11\n")
    again = _commit(repo, "the same idea, recommitted")
    assert again != worse
    assert judge.judge(again).attempt == 2


def test_a_ledger_recorded_under_another_metric_is_refused(tmp_path, judged):
    repo, spec_path = judged
    Judge(load_spec(spec_path)).judge(_candidate(repo, "12\n"))
    spec = json.loads(spec_path.read_text())
    spec_path.write_text(json.dumps({**spec, "goal": "maximize"}))
    with pytest.raises(UsageError, match="goal"):
        Judge(load_spec(spec_path)).judge(_candidate(repo, "9\n"))


def test_calibrate_and_audit(judged):
    repo, spec_path = judged
    judge = Judge(load_spec(spec_path))
    calibration = judge.calibrate(detect=0.5)
    assert calibration.sd_difference == 0.0
    assert not calibration.falsely_accepted
    assert calibration.recommended_rounds == 6

    with pytest.raises(UsageError, match="nothing has been accepted"):
        judge.audit()
    judge.judge(_candidate(repo, "7\n"))
    audit = judge.audit()
    assert audit.estimate.mean == 3.0
    kinds = [r["kind"] for r in Chain(load_spec(spec_path).ledger).records()]
    assert kinds == ["calibration", "judgment", "audit"]


def test_a_noisy_metric_still_accepts_a_clear_gain(tmp_path, repo):
    noisy = BENCH.replace(
        'print(f"seconds={value}")',
        'import random\nprint(f"seconds={value + random.gauss(0, 0.1)}")',
    )
    (repo / "bench.py").write_text(noisy)
    _commit(repo, "noisy baseline")
    spec_path = _spec(tmp_path, repo, rounds=8)
    judgment = Judge(load_spec(spec_path)).judge(_candidate(repo, "9\n"))
    assert judgment.verdict is Verdict.ACCEPTED
    assert judgment.estimate is not None and 0.5 < judgment.estimate.mean < 1.5


# The command line.


def test_cli_exit_codes_and_json(judged, capsys):
    repo, spec_path = judged
    better = _candidate(repo, "8\n")
    assert main(["judge", better, "--spec", str(spec_path)]) == 0
    assert capsys.readouterr().out.startswith("accepted:")

    worse = _candidate(repo, "9\n", branch="worse")
    assert main(["judge", worse, "--spec", str(spec_path), "--json"]) == 1
    record = json.loads(capsys.readouterr().out)
    assert record["verdict"] == "rejected" and record["incumbent"] == better

    assert main(["audit", "--spec", str(spec_path)]) == 0
    assert "improvement 2" in capsys.readouterr().out
    assert main(["calibrate", "--spec", str(spec_path), "--detect", "1"]) == 0
    assert '"rounds": 6' in capsys.readouterr().out
    assert main(["judge", "no-such-commit", "--spec", str(spec_path)]) == 2


def test_cli_reports_a_broken_measurement_as_exit_3(tmp_path, repo):
    (repo / "speed.txt").write_text("garbage\n")
    _commit(repo, "broken baseline")
    spec_path = _spec(tmp_path, repo)
    assert main(["judge", _candidate(repo, "9\n"), "--spec", str(spec_path)]) == 3


def test_run_as_a_command(judged):
    repo, spec_path = judged
    result = subprocess.run(
        [PY, "-m", "labloop.cli", "judge", _candidate(repo, "8\n"), "--spec", str(spec_path)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
