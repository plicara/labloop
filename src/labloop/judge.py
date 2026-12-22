"""Judge whether a commit beats the incumbent, and record the answer.

The agent explores however it likes and commits what it thinks is better.
The judge measures that commit against the incumbent in rounds, and only the
judge says whether it is accepted. It never edits, reverts or commits in the
agent's tree: each side is a throwaway snapshot built from git objects, with
the protected files taken from the trusted commit (see :mod:`labloop.snapshot`).

How a verdict is reached, and why each step is there, is measured in
``experiments/judge_statistics/RESULTS.md`` and recorded in
``.plicara/decisions/2026-12-19-labloop-2-is-a-judge.md``:

- Gates run first, in the candidate's snapshot, cheapest first. A failed
  validation gate is ``broken``; a failed verification gate is ``incorrect``.
- Each round runs both sides once, in an order drawn afresh every round, from
  the same directory and with the same environment. A fixed order let
  periodic interference accept identical code every time, and a warm cache
  about a third of the time.
- After a fixed number of rounds, one exact Wilcoxon signed-rank test on the
  per-round improvement minus the minimum effect decides. No early stopping:
  checking after every round accepted identical code up to 20% of the time.
- An accepted candidate's gain is estimated on fresh rounds that no verdict
  depends on. Estimates from the deciding rounds overstated gains about
  threefold, as the 1.x ledger did in every dogfood run.
- The incumbent is the last accepted candidate in the ledger, never a ref the
  agent could move. ``refs/labloop/accepted`` is written as a convenience.

A run's total gain is not the sum of its accepts: :meth:`Judge.audit` measures
the incumbent against the baseline directly.
"""

from __future__ import annotations

import math
import random
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .chain import Chain
from .isolation import executor_for
from .lock import LedgerLock
from .metrics import MetricNotFound, extract_metric
from .runner import Completed
from .snapshot import SnapshotError, export, overlay, resolve_commit, tree_of
from .spec import JudgeSpec
from .stats import Interval, mean_interval, rounds_for, wilcoxon_greater
from .types import Goal, UsageError

__all__ = ["Audit", "Calibration", "Judge", "Judgment", "Verdict"]

_TAIL = 2000


class Verdict(str, Enum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    INCONCLUSIVE = "inconclusive"
    BROKEN = "broken"
    INCORRECT = "incorrect"
    HARNESS_ERROR = "harness_error"


@dataclass
class Judgment:
    verdict: Verdict
    candidate: str
    incumbent: str
    advances: bool
    note: str
    rounds: list[dict[str, Any]] = field(default_factory=list)
    differences: list[float] = field(default_factory=list)
    p_accept: float | None = None
    p_reject: float | None = None
    decision_estimate: float | None = None
    estimate: Interval | None = None
    estimate_differences: list[float] = field(default_factory=list)
    gate: str | None = None
    tail: str | None = None
    attempt: int = 1
    candidate_tree: str | None = None
    incumbent_tree: str | None = None
    duration_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "judgment",
            "verdict": self.verdict.value,
            "candidate": self.candidate,
            "incumbent": self.incumbent,
            "advances": self.advances,
            "note": self.note,
            "rounds": self.rounds,
            "differences": self.differences,
            "p_accept": self.p_accept,
            "p_reject": self.p_reject,
            "decision_estimate": self.decision_estimate,
            "estimate": self.estimate.to_dict() if self.estimate else None,
            "estimate_differences": self.estimate_differences,
            "gate": self.gate,
            "tail": self.tail,
            "attempt": self.attempt,
            "candidate_tree": self.candidate_tree,
            "incumbent_tree": self.incumbent_tree,
            "duration_seconds": round(self.duration_seconds, 3),
        }


@dataclass
class Calibration:
    commit: str
    differences: list[float]
    sd_difference: float
    p_accept: float
    falsely_accepted: bool
    recommended_rounds: int | None
    detect: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "calibration",
            "commit": self.commit,
            "differences": self.differences,
            "sd_difference": self.sd_difference,
            "p_accept": self.p_accept,
            "falsely_accepted": self.falsely_accepted,
            "recommended_rounds": self.recommended_rounds,
            "detect": self.detect,
        }


@dataclass
class Audit:
    baseline: str
    incumbent: str
    differences: list[float]
    estimate: Interval
    p_accept: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "audit",
            "baseline": self.baseline,
            "incumbent": self.incumbent,
            "differences": self.differences,
            "estimate": self.estimate.to_dict(),
            "p_accept": self.p_accept,
        }


class _Failed(Exception):
    """A run produced no usable number. Carries which side and why."""

    def __init__(self, side: str, reason: str, tail: str) -> None:
        super().__init__(reason)
        self.side = side
        self.reason = reason
        self.tail = tail


def _sd(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))


class Judge:
    """Measures commits of ``spec.repo`` and appends verdicts to ``spec.ledger``.

    ``rng`` decides the order of the two runs in each round; by default it is
    the operating system's generator, so code under measurement cannot
    predict which side it is.
    """

    def __init__(self, spec: JudgeSpec, rng: random.Random | None = None) -> None:
        self.spec = spec
        self.rng: random.Random = rng or random.SystemRandom()
        self.chain = Chain(spec.ledger)
        self.executor = executor_for(spec)
        self._proof: dict[str, Any] | None = None

    # The record.

    def _records(self) -> list[dict[str, Any]]:
        records = self.chain.records()
        for record in records:
            spec = record.get("spec", {})
            for key in ("metric", "goal"):
                if key in spec and spec[key] != self.spec.describe()[key]:
                    raise UsageError(
                        f"the ledger {self.spec.ledger} was recorded with {key} "
                        f"{spec[key]!r}, and this spec says {self.spec.describe()[key]!r}. "
                        "Those numbers measure different things; use a new ledger."
                    )
        return records

    def incumbent(self) -> str:
        """The last candidate accepted against this spec's baseline, or the baseline."""
        current = self.spec.baseline
        for record in self._records():
            if (
                record.get("kind") == "judgment"
                and record.get("verdict") == Verdict.ACCEPTED.value
                and record.get("advances")
                and record.get("spec", {}).get("baseline") == self.spec.baseline
            ):
                current = record["candidate"]
        return current

    def _append(self, record: dict[str, Any]) -> None:
        spec = {**self.spec.describe(), "digest": self.spec.digest}
        isolation = self._proof or self.executor.describe()
        self.chain.append({**record, "spec": spec, "isolation": isolation, "at": time.time()})

    # Measurement.

    @contextmanager
    def _workspace(self) -> Iterator[Path]:
        work = Path(tempfile.mkdtemp(prefix="labloop-judge-"))
        try:
            # Prove the isolation before any candidate code runs, once per judge.
            if self._proof is None:
                self._proof = self.executor.verify(work)
            yield work
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _template(self, work: Path, commit: str, name: str) -> Path:
        trusted = work / "trusted"
        if not trusted.exists():
            export(self.spec.repo, self.spec.trusted_commit, trusted)
        template = work / name
        export(self.spec.repo, commit, template)
        overlay(trusted, template, self.spec.protect)
        self.executor.prepare(template)
        return template

    def _execute(self, work: Path, template: Path, command: str, timeout: float) -> Completed:
        # Every run, of either side, starts from a fresh copy at the same
        # path: nothing one run leaves behind reaches the next, and the two
        # sides cannot differ in where they run from.
        run_dir = work / "run"
        shutil.rmtree(run_dir, ignore_errors=True)
        shutil.copytree(template, run_dir, symlinks=True)
        try:
            return self.executor.run(command, run_dir, timeout)
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)

    def _measure(self, work: Path, template: Path, side: str) -> float:
        completed = self._execute(work, template, self.spec.run, self.spec.timeout)
        if completed.timed_out:
            raise _Failed(side, f"timed out after {self.spec.timeout:g}s", completed.tail)
        if not completed.ok:
            raise _Failed(side, f"exited {completed.returncode}", completed.tail)
        try:
            value = extract_metric(completed.output, self.spec.metric)
        except MetricNotFound as exc:
            raise _Failed(side, str(exc), completed.tail) from None
        if not math.isfinite(value):
            raise _Failed(side, f"{self.spec.metric} was {value}", completed.tail)
        return value

    def _improvement(self, incumbent: float, candidate: float) -> float:
        """Positive when the candidate is better, in the metric's own units."""
        if self.spec.goal is Goal.MINIMIZE:
            return incumbent - candidate
        return candidate - incumbent

    def _rounds(
        self, work: Path, incumbent: Path, candidate: Path, count: int
    ) -> tuple[list[dict[str, Any]], list[float]]:
        rounds: list[dict[str, Any]] = []
        differences: list[float] = []
        for _ in range(count):
            order = ["incumbent", "candidate"]
            self.rng.shuffle(order)
            values: dict[str, float] = {}
            for side in order:
                values[side] = self._measure(
                    work, incumbent if side == "incumbent" else candidate, side
                )
            rounds.append({"order": order, **values})
            differences.append(self._improvement(values["incumbent"], values["candidate"]))
        return rounds, differences

    # The three operations.

    def judge(self, candidate_ref: str, against: str | None = None) -> Judgment:
        """Judge ``candidate_ref`` against the incumbent, or against ``against``.

        A comparison against an explicit commit is recorded but never moves
        the incumbent.
        """
        spec = self.spec
        with LedgerLock(spec.ledger):
            start = time.monotonic()
            candidate = resolve_commit(spec.repo, candidate_ref)
            current = self.incumbent()
            incumbent = resolve_commit(spec.repo, against) if against else current
            advances = incumbent == current
            judgment = self._judge(candidate, incumbent, advances)
            judgment.duration_seconds = time.monotonic() - start
            self._append(judgment.to_dict())
            if judgment.verdict is Verdict.ACCEPTED and advances:
                self._publish(candidate)
            return judgment

    def _judge(self, candidate: str, incumbent: str, advances: bool) -> Judgment:
        spec = self.spec

        candidate_tree = tree_of(spec.repo, candidate)
        incumbent_tree = tree_of(spec.repo, incumbent)

        def verdict(v: Verdict, note: str, **fields: Any) -> Judgment:
            return Judgment(
                v,
                candidate,
                incumbent,
                advances,
                note,
                candidate_tree=candidate_tree,
                incumbent_tree=incumbent_tree,
                **fields,
            )

        if candidate_tree == incumbent_tree:
            return verdict(
                Verdict.REJECTED, "the candidate's files are identical to the incumbent's"
            )
        attempt = 1 + sum(
            1
            for r in self.chain.records()
            if r.get("kind") == "judgment"
            and r.get("candidate_tree") == candidate_tree
            and r.get("incumbent_tree") == incumbent_tree
        )

        with self._workspace() as work:
            try:
                incumbent_template = self._template(work, incumbent, "incumbent")
                candidate_template = self._template(work, candidate, "candidate")
            except SnapshotError as exc:
                return verdict(Verdict.BROKEN, f"cannot snapshot: {exc}", attempt=attempt)

            for gate in spec.gates:
                done = self._execute(work, candidate_template, gate.run, gate.timeout)
                if not done.ok:
                    failed = Verdict.BROKEN if gate.kind == "validation" else Verdict.INCORRECT
                    why = "timed out" if done.timed_out else f"exited {done.returncode}"
                    return verdict(
                        failed,
                        f"{gate.kind} gate {gate.name!r} {why}",
                        gate=gate.name,
                        tail=done.tail[-_TAIL:],
                        attempt=attempt,
                    )

            try:
                rounds, differences = self._rounds(
                    work, incumbent_template, candidate_template, spec.rounds
                )
            except _Failed as failure:
                if failure.side == "candidate":
                    return verdict(
                        Verdict.BROKEN,
                        f"the candidate's run {failure.reason}",
                        tail=failure.tail[-_TAIL:],
                        attempt=attempt,
                    )
                return verdict(
                    Verdict.HARNESS_ERROR,
                    f"the incumbent's run {failure.reason}; the measurement itself is broken",
                    tail=failure.tail[-_TAIL:],
                    attempt=attempt,
                )

            shifted = [d - spec.min_effect for d in differences]
            p_accept = wilcoxon_greater(shifted)
            p_reject = wilcoxon_greater([-d for d in shifted])
            decided = {
                "rounds": rounds,
                "differences": differences,
                "p_accept": p_accept,
                "p_reject": p_reject,
                "decision_estimate": sum(differences) / len(differences),
                "attempt": attempt,
            }
            margin = f" by more than {spec.min_effect:g}" if spec.min_effect else ""
            if p_accept < spec.alpha:
                try:
                    _, fresh = self._rounds(
                        work, incumbent_template, candidate_template, spec.estimate_rounds
                    )
                except _Failed as failure:
                    return verdict(
                        Verdict.HARNESS_ERROR,
                        f"the {failure.side}'s run {failure.reason} while estimating the gain",
                        tail=failure.tail[-_TAIL:],
                        **decided,
                    )
                estimate = mean_interval(fresh)
                return verdict(
                    Verdict.ACCEPTED,
                    f"better{margin} (p = {p_accept:.3g}); estimated gain {estimate.mean:.4g} "
                    f"[{estimate.low:.4g}, {estimate.high:.4g}] on {len(fresh)} fresh rounds",
                    estimate=estimate,
                    estimate_differences=fresh,
                    **decided,
                )
            if all(d == 0 for d in shifted):
                return verdict(
                    Verdict.REJECTED, f"tied in every round{margin}; a tie is not an improvement",
                    **decided,
                )
            if p_reject < spec.alpha:
                return verdict(
                    Verdict.REJECTED, f"not better{margin} (p = {p_reject:.3g})", **decided
                )
            return verdict(
                Verdict.INCONCLUSIVE,
                f"no clear difference{margin} after {len(differences)} rounds "
                f"(p = {p_accept:.3g}); mean improvement {decided['decision_estimate']:.4g}",
                **decided,
            )

    def _publish(self, candidate: str) -> None:
        """Point refs/labloop/accepted at the new incumbent.

        Best effort: the ledger, not the ref, is the record of what was accepted.
        """
        subprocess.run(
            ["git", "-C", str(self.spec.repo), "update-ref", "refs/labloop/accepted", candidate],
            capture_output=True,
        )

    def calibrate(self, rounds: int | None = None, detect: float | None = None) -> Calibration:
        """Judge the incumbent against itself: how far apart do identical runs come out?"""
        spec = self.spec
        count = rounds or spec.rounds
        if count < 6:
            raise UsageError("calibration needs at least 6 rounds")
        with LedgerLock(spec.ledger):
            commit = self.incumbent()
            with self._workspace() as work:
                template = self._template(work, commit, "incumbent")
                try:
                    _, differences = self._rounds(work, template, template, count)
                except _Failed as failure:
                    raise UsageError(
                        f"the incumbent's run {failure.reason}; fix the measurement first.\n"
                        f"{failure.tail[-_TAIL:]}"
                    ) from None
            p_accept = wilcoxon_greater([d - spec.min_effect for d in differences])
            sd = _sd(differences)
            effect = detect if detect is not None else (spec.min_effect or None)
            result = Calibration(
                commit=commit,
                differences=differences,
                sd_difference=sd,
                p_accept=p_accept,
                falsely_accepted=p_accept < spec.alpha,
                recommended_rounds=rounds_for(sd, effect, spec.alpha) if effect else None,
                detect=effect,
            )
            self._append(result.to_dict())
            return result

    def audit(self, rounds: int | None = None) -> Audit:
        """Measure the incumbent against the baseline: the run's real total gain."""
        spec = self.spec
        count = rounds or spec.audit_rounds
        if count < 6:
            raise UsageError("an audit needs at least 6 rounds")
        with LedgerLock(spec.ledger):
            incumbent = self.incumbent()
            if incumbent == spec.baseline:
                raise UsageError("nothing has been accepted yet; the incumbent is the baseline")
            with self._workspace() as work:
                baseline_template = self._template(work, spec.baseline, "baseline")
                incumbent_template = self._template(work, incumbent, "incumbent")
                try:
                    _, differences = self._rounds(
                        work, baseline_template, incumbent_template, count
                    )
                except _Failed as failure:
                    side = "baseline" if failure.side == "incumbent" else "incumbent"
                    raise UsageError(
                        f"the {side}'s run {failure.reason}.\n{failure.tail[-_TAIL:]}"
                    ) from None
            result = Audit(
                baseline=spec.baseline,
                incumbent=incumbent,
                differences=differences,
                estimate=mean_interval(differences),
                p_accept=wilcoxon_greater(differences),
            )
            self._append(result.to_dict())
            return result
