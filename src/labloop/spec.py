"""The judge spec: what is measured, how, and against what.

The operator owns the spec, and the agent must not be able to change it: the
evaluator command, the metric, the baseline and the protected files are what
make a verdict mean anything. So the spec file and the ledger are refused
when they live inside the agent's repository, the baseline and trusted
commits must be full commit ids rather than names a branch move could
redirect, and unknown keys are refused rather than ignored, so a typo cannot
silently drop a protection.

A spec is a JSON object. Relative paths are resolved against the spec file's
own directory::

    {
      "repo": "../agent-repo",
      "run": "python bench.py",
      "metric": "seconds",
      "goal": "minimize",
      "baseline": "<40-hex commit id>",
      "protect": ["bench.py", "data/holdout"],
      "gates": [{"name": "tests", "run": "python -m pytest -q", "kind": "verification"}],
      "isolation": "container",
      "container": {"image": "docker.io/library/python:3.12-slim"}
    }

``"isolation": "none"`` runs candidate code on the host instead, and must be
said explicitly.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .types import Goal, UsageError

__all__ = ["ContainerConfig", "Gate", "JudgeSpec", "load_spec"]

_SHA = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_GATE_KINDS = ("validation", "verification")
_KEYS = {
    "repo",
    "run",
    "metric",
    "goal",
    "baseline",
    "trusted",
    "protect",
    "inputs",
    "gates",
    "rounds",
    "estimate_rounds",
    "audit_rounds",
    "min_effect",
    "alpha",
    "timeout",
    "ledger",
    "isolation",
    "container",
}
_CONTAINER_KEYS = {"engine", "image", "runtime", "memory", "cpus", "pids", "env"}
_ENGINES = ("podman", "docker")
_MEMORY = re.compile(r"^[1-9][0-9]*[kmg]?$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class Gate:
    """A command that must pass, in the candidate's snapshot, before any timing round.

    ``validation`` gates come first and their failure is ``broken``;
    ``verification`` gates follow and their failure is ``incorrect``.
    """

    name: str
    run: str
    kind: str = "verification"
    timeout: float = 600.0


@dataclass(frozen=True)
class ContainerConfig:
    """How each run is contained, under ``"isolation": "container"``.

    Every run and every gate gets a fresh container from ``image`` with no
    network, a read-only root filesystem, no capabilities, a non-root user and
    these limits. Only ``env`` is passed in: never the host's environment,
    which is where credentials live.
    """

    image: str
    engine: str = "podman"
    runtime: str | None = None
    memory: str | None = "4g"
    cpus: float | None = None
    pids: int | None = 1024
    env: dict[str, str] = field(default_factory=dict)

    def describe(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "image": self.image,
            "runtime": self.runtime,
            "memory": self.memory,
            "cpus": self.cpus,
            "pids": self.pids,
            "env": sorted(self.env),
        }


@dataclass(frozen=True)
class JudgeSpec:
    repo: Path
    run: str
    metric: str
    goal: Goal
    baseline: str
    ledger: Path
    trusted: str = ""
    protect: tuple[str, ...] = ()
    inputs: dict[str, Path] = field(default_factory=dict)
    gates: tuple[Gate, ...] = ()
    rounds: int = 12
    estimate_rounds: int = 4
    audit_rounds: int = 30
    min_effect: float = 0.0
    alpha: float = 0.05
    timeout: float = 600.0
    isolation: str = "none"
    container: ContainerConfig | None = None
    digest: str = ""

    @property
    def trusted_commit(self) -> str:
        return self.trusted or self.baseline

    def describe(self) -> dict[str, Any]:
        """What a judgment's verdict depends on, for the ledger."""
        return {
            "run": self.run,
            "metric": self.metric,
            "goal": self.goal.value,
            "baseline": self.baseline,
            "trusted": self.trusted_commit,
            "protect": list(self.protect),
            "inputs": sorted(self.inputs),
            "gates": [g.name for g in self.gates],
            "min_effect": self.min_effect,
            "alpha": self.alpha,
            "isolation": self.isolation,
            "container": self.container.describe() if self.container else None,
        }


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _toplevel(repo: Path) -> Path:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        raise UsageError(f"spec repo {repo} is not a git repository") from None
    return Path(out).resolve()


def _commit_exists(repo: Path, sha: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-t", sha], capture_output=True, text=True
    )
    return result.returncode == 0 and result.stdout.strip() == "commit"


def _relative_pattern(pattern: object, what: str) -> str:
    if not isinstance(pattern, str) or not pattern.strip():
        raise UsageError(f"{what} must be a non-empty string")
    path = Path(pattern)
    if path.is_absolute() or pattern.startswith("~") or ".." in path.parts:
        raise UsageError(f"{what} {pattern!r} must be relative to the repository root")
    return pattern


def _positive_int(raw: dict[str, Any], key: str, default: int, floor: int) -> int:
    value = raw.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < floor:
        raise UsageError(f"spec {key!r} must be an integer of at least {floor}")
    return value


def _number(raw: dict[str, Any], key: str, default: float) -> float:
    value = raw.get(key, default)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise UsageError(f"spec {key!r} must be a number")
    return float(value)


def load_spec(path: str | Path) -> JudgeSpec:
    """Read and validate a judge spec. Raises UsageError naming what is wrong."""
    spec_path = Path(path).resolve()
    try:
        text = spec_path.read_text()
    except OSError as exc:
        raise UsageError(f"cannot read judge spec {spec_path}: {exc.strerror}") from None
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise UsageError(f"judge spec {spec_path} is not valid JSON: {exc}") from None
    if not isinstance(raw, dict):
        raise UsageError(f"judge spec {spec_path} must be a JSON object")
    unknown = sorted(set(raw) - _KEYS)
    if unknown:
        raise UsageError(f"judge spec has unknown keys: {', '.join(unknown)}")
    for key in ("repo", "run", "metric", "baseline"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise UsageError(f"judge spec needs {key!r}")

    base = spec_path.parent
    repo = _toplevel((base / raw["repo"]).resolve())
    if _inside(spec_path, repo):
        raise UsageError(
            f"the judge spec {spec_path} is inside the agent's repository {repo}; "
            "the agent could rewrite what measures it. Keep it outside."
        )
    ledger = (base / raw.get("ledger", "judgments.jsonl")).resolve()
    if _inside(ledger, repo):
        raise UsageError(
            f"the ledger {ledger} is inside the agent's repository {repo}; "
            "the agent could rewrite the record. Keep it outside."
        )

    isolation = raw.get("isolation")
    if isolation not in ("container", "none"):
        raise UsageError(
            'judge spec needs "isolation": "container", or "none" to run candidate code on '
            "this host with your permissions. There is no default: say which."
        )
    container = _container(raw.get("container")) if isolation == "container" else None
    if isolation == "none" and "container" in raw:
        raise UsageError('a "container" block needs "isolation": "container"')

    try:
        goal = Goal(raw.get("goal", "minimize"))
    except ValueError:
        raise UsageError('spec "goal" must be "minimize" or "maximize"') from None

    commits: dict[str, str] = {}
    for key in ("baseline", "trusted"):
        if key not in raw:
            continue
        sha = raw[key]
        if not isinstance(sha, str) or not _SHA.match(sha):
            raise UsageError(
                f"spec {key!r} must be a full commit id, not {sha!r}: a branch or tag name "
                "can be moved by whoever can write the repository"
            )
        if not _commit_exists(repo, sha):
            raise UsageError(f"spec {key!r} {sha} is not a commit in {repo}")
        commits[key] = sha

    protect = tuple(_relative_pattern(p, "protected pattern") for p in raw.get("protect", []))

    inputs: dict[str, Path] = {}
    raw_inputs = raw.get("inputs", {})
    if not isinstance(raw_inputs, dict):
        raise UsageError('spec "inputs" must map a path in the snapshot to a path on disk')
    for target, source in raw_inputs.items():
        _relative_pattern(target, "input path")
        if not isinstance(source, str):
            raise UsageError(f"input {target!r} must name a path on disk")
        resolved = (base / source).resolve()
        if not resolved.exists():
            raise UsageError(f"input {target!r} points at {resolved}, which does not exist")
        if _inside(resolved, repo):
            raise UsageError(
                f"input {target!r} is inside the agent's repository; inputs are for data "
                "the agent must not edit"
            )
        inputs[target] = resolved

    gates: list[Gate] = []
    raw_gates = raw.get("gates", [])
    if not isinstance(raw_gates, list):
        raise UsageError('spec "gates" must be a list')
    for entry in raw_gates:
        if not isinstance(entry, dict) or not isinstance(entry.get("run"), str):
            raise UsageError('each gate needs a "run" command')
        kind = entry.get("kind", "verification")
        if kind not in _GATE_KINDS:
            raise UsageError(f"gate kind must be one of {', '.join(_GATE_KINDS)}, not {kind!r}")
        extra = sorted(set(entry) - {"name", "run", "kind", "timeout"})
        if extra:
            raise UsageError(f"gate has unknown keys: {', '.join(extra)}")
        gates.append(
            Gate(
                name=str(entry.get("name", entry["run"])),
                run=entry["run"],
                kind=kind,
                timeout=_number(entry, "timeout", 600.0),
            )
        )
    gates.sort(key=lambda g: _GATE_KINDS.index(g.kind))  # validation first

    alpha = _number(raw, "alpha", 0.05)
    if not 0.0 < alpha < 0.5:
        raise UsageError('spec "alpha" must be between 0 and 0.5')
    min_effect = _number(raw, "min_effect", 0.0)
    if min_effect < 0:
        raise UsageError('spec "min_effect" must not be negative')
    timeout = _number(raw, "timeout", 600.0)
    if timeout <= 0:
        raise UsageError('spec "timeout" must be positive')

    return JudgeSpec(
        repo=repo,
        run=raw["run"],
        metric=raw["metric"],
        goal=goal,
        baseline=commits["baseline"],
        trusted=commits.get("trusted", ""),
        ledger=ledger,
        protect=protect,
        inputs=inputs,
        gates=tuple(gates),
        rounds=_positive_int(raw, "rounds", 12, 6),
        estimate_rounds=_positive_int(raw, "estimate_rounds", 4, 2),
        audit_rounds=_positive_int(raw, "audit_rounds", 30, 6),
        min_effect=min_effect,
        alpha=alpha,
        timeout=timeout,
        isolation=isolation,
        container=container,
        digest=hashlib.sha256(text.encode()).hexdigest(),
    )


def _container(raw: object) -> ContainerConfig:
    if not isinstance(raw, dict):
        raise UsageError('"isolation": "container" needs a "container" block naming an image')
    unknown = sorted(set(raw) - _CONTAINER_KEYS)
    if unknown:
        raise UsageError(f"container block has unknown keys: {', '.join(unknown)}")
    image = raw.get("image")
    if not isinstance(image, str) or not image.strip():
        raise UsageError('the container block needs an "image"')
    engine = raw.get("engine", "podman")
    if engine not in _ENGINES:
        raise UsageError(f"container engine must be one of {', '.join(_ENGINES)}, not {engine!r}")
    runtime = raw.get("runtime")
    if runtime is not None and (not isinstance(runtime, str) or not runtime.strip()):
        raise UsageError('container "runtime" must name an OCI runtime, such as "runsc"')
    memory = raw.get("memory", "4g")
    if memory is not None and (not isinstance(memory, str) or not _MEMORY.match(memory)):
        raise UsageError('container "memory" must look like "512m" or "4g", or be null')
    cpus = raw.get("cpus")
    if cpus is not None and (
        not isinstance(cpus, (int, float)) or isinstance(cpus, bool) or cpus <= 0
    ):
        raise UsageError('container "cpus" must be a positive number, or null')
    pids = raw.get("pids", 1024)
    if pids is not None and (not isinstance(pids, int) or isinstance(pids, bool) or pids < 16):
        raise UsageError('container "pids" must be an integer of at least 16, or null')
    env = raw.get("env", {})
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and _ENV_NAME.match(k) and isinstance(v, str) for k, v in env.items()
    ):
        raise UsageError('container "env" must map variable names to strings')
    return ContainerConfig(
        image=image,
        engine=engine,
        runtime=runtime,
        memory=memory,
        cpus=float(cpus) if cpus is not None else None,
        pids=pids,
        env=dict(env),
    )
