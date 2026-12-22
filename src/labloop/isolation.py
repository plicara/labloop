"""Where candidate code runs, and the proof that it is contained.

Every run and gate executes a candidate's code. Under ``"isolation": "none"``
that happens on this host with the operator's permissions. Under
``"isolation": "container"`` each one gets a fresh container:

- no network;
- a read-only root filesystem;
- no capabilities, and no way to gain new privileges;
- a non-root user;
- pid, memory and CPU limits;
- the snapshot mounted at ``/work``, the same path for both sides;
- declared inputs mounted read-only;
- only the spec's own environment variables, never the host's, which is
  where credentials live.

A container that is merely believed to be isolated is not enough. In a 2026
UK AISI incident, a supposedly isolated container still had network access.
Engines also degrade quietly: rootless Podman on cgroup v1 prints a warning
and ignores every resource limit. So before judging anything,
:meth:`ContainerExecutor.verify` runs a probe inside a container built
exactly as the runs will be, and refuses to go on unless every property
above holds from the inside. The probe also checks that the ledger and the
agent's repository are not visible.

Containers share the host's kernel. For hostile code, set ``"runtime":
"runsc"`` to run under gVisor, or judge on a disposable VM.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from .runner import Completed, run_command
from .snapshot import link_inputs, real_parents, remove_path
from .spec import ContainerConfig, JudgeSpec

__all__ = [
    "ContainerExecutor",
    "Executor",
    "HostExecutor",
    "IsolationError",
    "check_probe",
    "executor_for",
]

WORK = "/work"
_NOBODY = "65534:65534"
_UNITS = {"k": 1024, "m": 1024**2, "g": 1024**3}


class IsolationError(RuntimeError):
    """The isolation the spec asks for is not in force on this host."""


class Executor(Protocol):
    def describe(self) -> dict[str, Any]: ...

    def prepare(self, template: Path) -> None:
        """Put the declared inputs into a snapshot."""

    def run(self, command: str, run_dir: Path, timeout: float) -> Completed: ...

    def verify(self, scratch: Path) -> dict[str, Any]:
        """Prove the isolation holds, or raise IsolationError. Returns the proof."""


class HostExecutor:
    """Runs on this host, as the operator. The explicit ``"isolation": "none"``."""

    def __init__(self, inputs: Mapping[str, Path]) -> None:
        self.inputs = dict(inputs)
        # One environment for every run of every side: identical names,
        # values and size, so neither side's stack starts somewhere else.
        self._env = {k: v for k, v in os.environ.items() if not k.startswith("LABLOOP_")}

    def describe(self) -> dict[str, Any]:
        return {"isolation": "none"}

    def prepare(self, template: Path) -> None:
        link_inputs(template, self.inputs)

    def run(self, command: str, run_dir: Path, timeout: float) -> Completed:
        return run_command(command, cwd=run_dir, timeout=timeout, env=self._env)

    def verify(self, scratch: Path) -> dict[str, Any]:
        return {"isolation": "none"}


def _bytes(memory: str) -> int:
    unit = memory[-1]
    return int(memory[:-1]) * _UNITS[unit] if unit in _UNITS else int(memory)


_PROBE = r"""
if [ -d /sys/class/net ]; then echo "net=$(ls /sys/class/net | tr '\n' ' ')"; fi
if [ -r /proc/net/dev ]; then
  echo "netdev=$(tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d ' ' | tr '\n' ' ')"
fi
echo "kernel=$(uname -r)"
echo "capeff=$(sed -n 's/^CapEff:[[:space:]]*//p' /proc/self/status)"
echo "uid=$(id -u)"
w=readonly
for d in /var/tmp /usr /; do
  if touch "$d/.labloop-probe" 2>/dev/null; then w=writable; fi
done
echo "rootfs=$w"
if echo probe > ./.labloop-probe 2>/dev/null; then echo work=writable; else echo work=readonly; fi
while read -r _ _ _ _ point options _; do
  case "$point" in /|/work/*) echo "mount:$point=$options" ;; esac
done < /proc/self/mountinfo
for f in /sys/fs/cgroup/pids.max /sys/fs/cgroup/pids/pids.max; do
  if [ -r "$f" ]; then echo "pids=$(cat "$f")"; break; fi
done
for f in /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory/memory.limit_in_bytes; do
  if [ -r "$f" ]; then echo "memory=$(cat "$f")"; break; fi
done
if [ -r /sys/fs/cgroup/cpu.max ]; then
  echo "cpu=$(cat /sys/fs/cgroup/cpu.max)"
elif [ -r /sys/fs/cgroup/cpu/cpu.cfs_quota_us ]; then
  echo "cpu=$(cat /sys/fs/cgroup/cpu/cpu.cfs_quota_us) $(cat /sys/fs/cgroup/cpu/cpu.cfs_period_us)"
fi
"""


def _probe_script(inputs: Sequence[str], hidden: Sequence[str]) -> str:
    lines = [_PROBE]
    for rel in inputs:
        q = shlex.quote(f"{WORK}/{rel}")
        lines.append(
            f"if [ -d {q} ]; then t={q}/.labloop-probe; touch \"$t\" 2>/dev/null && w=1 || w=0;"
            f" else (: >> {q}) 2>/dev/null && w=1 || w=0; fi;"
            f" echo \"input:{rel}=$([ $w = 1 ] && echo writable || echo readonly)\""
        )
    for path in hidden:
        q = shlex.quote(path)
        lines.append(f"if [ -e {q} ]; then echo \"visible:{path}\"; fi")
    lines.append("echo probe=done")
    return "\n".join(lines)


def check_probe(
    output: str,
    config: ContainerConfig,
    inputs: Sequence[str],
    hidden: Sequence[str],
) -> list[str]:
    """Every isolation property the probe's output fails to show. Empty means proven."""
    facts: dict[str, str] = {}
    visible: list[str] = []
    for line in output.splitlines():
        if line.startswith("visible:"):
            visible.append(line[len("visible:") :])
        elif "=" in line:
            key, _, value = line.partition("=")
            facts[key.strip()] = value.strip()
    if facts.get("probe") != "done":
        return ["the probe did not finish; its output was:\n" + output[-2000:]]

    problems: list[str] = []
    if "net" not in facts and "netdev" not in facts:
        problems.append(
            "the probe could not list network interfaces, so cannot show there are none"
        )
    interfaces = sorted(set(facts.get("net", "").split()) | set(facts.get("netdev", "").split()))
    if any(i != "lo" for i in interfaces):
        problems.append(f"network interfaces other than loopback: {' '.join(interfaces)}")
    if facts.get("capeff", "").strip("0") != "":
        problems.append(f"effective capabilities are not empty: {facts.get('capeff')}")
    if facts.get("uid") in (None, "", "0"):
        problems.append("the run is root inside the container")
    def read_only(point: str) -> bool:
        return "ro" in facts.get(f"mount:{point}", "").split(",")

    # A failed write alone proves little: the run user may simply lack
    # permission. The mount must be read-only too.
    if facts.get("rootfs") != "readonly" or not read_only("/"):
        problems.append("the root filesystem is writable, or not mounted read-only")
    if facts.get("work") != "writable":
        problems.append(f"the snapshot at {WORK} is not writable, so no experiment could run")
    for rel in inputs:
        if facts.get(f"input:{rel}") != "readonly" or not read_only(f"{WORK}/{rel}"):
            problems.append(f"input {rel} is writable, or not mounted read-only")
    for path in visible:
        problems.append(f"{path} is visible inside the container")
    if config.pids is not None and facts.get("pids") != str(config.pids):
        if "gvisor" in facts.get("kernel", ""):
            problems.append(
                f"the pid limit of {config.pids} cannot be shown from inside gVisor, which "
                'does not expose it; set "pids": null to accept an unproven pid limit'
            )
        else:
            problems.append(
                f"the pid limit is {facts.get('pids', 'not visible')}, not {config.pids}: "
                "the engine ignored it"
            )
    if config.memory is not None and facts.get("memory") != str(_bytes(config.memory)):
        problems.append(
            f"the memory limit is {facts.get('memory', 'not visible')}, not "
            f"{_bytes(config.memory)} bytes: the engine ignored it"
        )
    if config.cpus is not None:
        quota, _, period = facts.get("cpu", "").partition(" ")
        try:
            effective = int(quota) / int(period)
        except ValueError:
            effective = None
        if effective is None or abs(effective - config.cpus) > 0.01:
            problems.append(
                f"the CPU limit is {facts.get('cpu', 'not visible')}, not {config.cpus}: "
                "the engine ignored it"
            )
    return problems


class ContainerExecutor:
    """Runs each command in a fresh, locked-down container."""

    def __init__(self, config: ContainerConfig, inputs: Mapping[str, Path], hidden: Sequence[Path]):
        self.config = config
        self.inputs = dict(inputs)
        self.hidden = [str(p) for p in hidden]
        self._image_id: str | None = None
        self._root = os.geteuid() == 0 if hasattr(os, "geteuid") else False

    def describe(self) -> dict[str, Any]:
        return {"isolation": "container", **self.config.describe(), "image_id": self._image_id}

    def _engine(self) -> str:
        found = shutil.which(self.config.engine)
        if found is None:
            raise IsolationError(
                f"{self.config.engine} is not installed; the spec asks for container isolation"
            )
        return found

    def image_id(self) -> str:
        """The image's content id, pulled if absent. Both sides of a judgment run exactly this."""
        if self._image_id is None:
            engine = self._engine()
            inspect = [engine, "image", "inspect", "--format", "{{.Id}}", self.config.image]
            found = subprocess.run(inspect, capture_output=True, text=True)
            if found.returncode != 0:
                pulled = subprocess.run(
                    [engine, "pull", self.config.image], capture_output=True, text=True
                )
                if pulled.returncode != 0:
                    raise IsolationError(
                        f"cannot pull {self.config.image}: {pulled.stderr.strip()[-500:]}"
                    )
                found = subprocess.run(inspect, capture_output=True, text=True)
            if found.returncode != 0 or not found.stdout.strip():
                raise IsolationError(f"cannot inspect {self.config.image}: {found.stderr.strip()}")
            self._image_id = found.stdout.strip().splitlines()[0]
        return self._image_id

    def prepare(self, template: Path) -> None:
        # Inputs are bind-mounted read-only over whatever the candidate put at
        # their paths. The mount point must exist, and be the right kind.
        for rel, source in self.inputs.items():
            destination = real_parents(template, PurePosixPath(rel))
            if destination.is_symlink() or destination.exists():
                remove_path(destination)
            if source.is_dir():
                destination.mkdir()
            else:
                destination.touch()

    def argv(self, command: str, run_dir: Path, name: str) -> list[str]:
        c = self.config
        args = [
            self._engine(),
            "run",
            "--rm",
            "--name",
            name,
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--workdir",
            WORK,
            "--env",
            "HOME=/tmp",
        ]
        if c.engine == "podman":
            # Podman's --read-only otherwise mounts writable tmpfs over /var/tmp
            # and /run as well. Only the /tmp above is intended.
            args += ["--read-only-tmpfs=false"]
        if c.runtime:
            args += ["--runtime", c.runtime]
        if c.pids is not None:
            args += ["--pids-limit", str(c.pids)]
        if c.memory is not None:
            args += ["--memory", c.memory]
        if c.cpus is not None:
            args += ["--cpus", f"{c.cpus:g}"]
        if self._root:
            args += ["--user", _NOBODY]
        elif c.engine == "podman":
            args += ["--userns", "keep-id"]
        else:
            args += ["--user", f"{os.getuid()}:{os.getgid()}"]
        for key, value in sorted(c.env.items()):
            args += ["--env", f"{key}={value}"]
        args += ["--volume", f"{run_dir}:{WORK}:rw"]
        for rel, source in sorted(self.inputs.items()):
            args += ["--volume", f"{source}:{WORK}/{rel}:ro"]
        args += [self.image_id(), "sh", "-c", command]
        return args

    def run(self, command: str, run_dir: Path, timeout: float) -> Completed:
        if self._root:
            # Runs are an unprivileged user; it must be able to write its copy.
            subprocess.run(["chown", "-R", _NOBODY, str(run_dir)], check=True)
        name = f"labloop-{uuid.uuid4().hex[:16]}"
        try:
            return run_command(shlex.join(self.argv(command, run_dir, name)), timeout=timeout)
        finally:
            # Killing the client does not stop the container; remove it by name.
            subprocess.run(
                [self._engine(), "rm", "--force", name],
                capture_output=True,
            )

    def verify(self, scratch: Path) -> dict[str, Any]:
        probe_dir = scratch / "probe"
        shutil.rmtree(probe_dir, ignore_errors=True)
        probe_dir.mkdir(parents=True)
        self.prepare(probe_dir)
        script = _probe_script(sorted(self.inputs), self.hidden)
        done = self.run(script, probe_dir, timeout=120)
        shutil.rmtree(probe_dir, ignore_errors=True)
        if done.timed_out or (done.returncode not in (0, None) and "probe=done" not in done.output):
            raise IsolationError(
                f"the isolation probe could not run in {self.config.image} "
                f"(exit {done.returncode}):\n{done.tail.strip()}"
            )
        problems = check_probe(done.output, self.config, sorted(self.inputs), self.hidden)
        if problems:
            raise IsolationError(
                "container isolation is not in force, so nothing was judged:\n- "
                + "\n- ".join(problems)
            )
        return self.describe()


def executor_for(spec: JudgeSpec) -> Executor:
    if spec.isolation == "container":
        assert spec.container is not None
        hidden = [spec.ledger, spec.repo]
        return ContainerExecutor(spec.container, spec.inputs, hidden)
    return HostExecutor(spec.inputs)
