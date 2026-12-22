"""Container isolation: the arguments, the probe, and escapes that must fail.

The unit tests need no container engine. The rest run real containers and are
skipped when none works, unless `--require-container` is passed, as the CI
container job does. Choose the engine, OCI runtime and image with
LABLOOP_TEST_ENGINE (default podman), LABLOOP_TEST_RUNTIME (default the
engine's own) and LABLOOP_TEST_IMAGE (default python:3.12-alpine).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from labloop import (
    ContainerConfig,
    ContainerExecutor,
    IsolationError,
    Judge,
    UsageError,
    Verdict,
    load_spec,
)
from labloop.isolation import check_probe

from .conftest import run_git
from .test_judge import _candidate, _commit, _spec

ENGINE = os.environ.get("LABLOOP_TEST_ENGINE", "podman")
RUNTIME = os.environ.get("LABLOOP_TEST_RUNTIME") or None
IMAGE = os.environ.get("LABLOOP_TEST_IMAGE", "docker.io/library/python:3.12-alpine")


# Arguments, with no engine.


def _offline(config: ContainerConfig, inputs=None, hidden=()) -> ContainerExecutor:
    executor = ContainerExecutor(config, inputs or {}, hidden)
    executor._engine = lambda: "podman"  # type: ignore[method-assign]
    executor._image_id = "sha256:abc"
    return executor


def test_argv_locks_the_container_down(tmp_path, monkeypatch):
    monkeypatch.setenv("JUDGE_TEST_SECRET", "hunter2")
    data = tmp_path / "data"
    data.mkdir()
    config = ContainerConfig(image="img", runtime="runsc", cpus=2, env={"SEED": "1"})
    argv = _offline(config, {"data/holdout": data}).argv("python bench.py", tmp_path / "run", "n")
    joined = " ".join(argv)

    for flag in ("--network none", "--read-only", "--read-only-tmpfs=false", "--cap-drop ALL",
                 "no-new-privileges",
                 "--runtime runsc", "--pids-limit 1024", "--memory 4g", "--cpus 2", "--rm"):
        assert flag in joined
    assert f"{tmp_path / 'run'}:/work:rw" in argv
    assert f"{data}:/work/data/holdout:ro" in argv
    assert "SEED=1" in argv and "HOME=/tmp" in argv
    assert "hunter2" not in joined
    assert argv[-4:] == ["sha256:abc", "sh", "-c", "python bench.py"]
    if os.geteuid() == 0:
        assert "65534:65534" in argv
    else:
        assert "keep-id" in argv


def test_null_limits_are_left_out():
    config = ContainerConfig(image="img", memory=None, pids=None)
    joined = " ".join(_offline(config).argv("true", Path("/r"), "n"))
    assert "--memory" not in joined and "--pids-limit" not in joined and "--cpus" not in joined


def test_container_spec_validation(tmp_path, repo):
    _commit(repo, "baseline")
    good = json.loads(_spec(tmp_path, repo).read_text())
    path = tmp_path / "operator" / "c.json"

    def load(**changes):
        path.write_text(json.dumps({**good, **changes}))
        return load_spec(path)

    spec = load(isolation="container", container={"image": "img", "runtime": "runsc"})
    assert spec.container is not None and spec.container.runtime == "runsc"
    assert spec.describe()["container"]["image"] == "img"
    for bad, message in [
        ({"isolation": "container"}, "container"),
        ({"isolation": "container", "container": {}}, "image"),
        ({"isolation": "container", "container": {"image": "i", "shell": "x"}}, "unknown"),
        ({"isolation": "container", "container": {"image": "i", "engine": "lxc"}}, "engine"),
        ({"isolation": "container", "container": {"image": "i", "memory": "lots"}}, "memory"),
        ({"isolation": "container", "container": {"image": "i", "env": {"A B": "1"}}}, "env"),
        ({"isolation": "none", "container": {"image": "i"}}, "container"),
        ({"isolation": "sandbox"}, "isolation"),
    ]:
        with pytest.raises(UsageError, match=message):
            load(**bad)


# The probe's checks, on outputs a real engine would print.

CONFIG = ContainerConfig(image="img", memory="1g", cpus=1.0, pids=256)
CONTAINED = """\
net=lo
netdev=lo
capeff=0000000000000000
uid=65534
rootfs=readonly
work=writable
kernel=6.8.0
pids=256
memory=1073741824
cpu=100000 100000
input:data=readonly
mount:/=ro,relatime
mount:/work/data=ro,nosuid,nodev,relatime
probe=done
"""


def test_a_contained_probe_passes():
    assert check_probe(CONTAINED, CONFIG, ["data"], ["/srv/ledger.jsonl"]) == []


def test_gvisor_with_no_interfaces_and_no_pid_limit_passes():
    # gVisor under --network none shows no interfaces at all, not even loopback.
    output = (
        CONTAINED.replace("net=lo\n", "")
        .replace("netdev=lo", "netdev=")
        .replace("kernel=6.8.0", "kernel=4.19.0-gvisor")
        .replace("pids=256", "pids=max")
    )
    config = ContainerConfig(image="img", memory="1g", cpus=1.0, pids=None)
    assert check_probe(output, config, ["data"], ["/srv/ledger.jsonl"]) == []


@pytest.mark.parametrize(
    ("change", "complaint"),
    [
        (("net=lo", "net=eth0 lo"), "network"),
        (("netdev=lo", "netdev=lo eth0"), "network"),
        (("net=lo\nnetdev=lo\n", ""), "could not list"),
        (("kernel=6.8.0\npids=256", "kernel=4.19.0-gvisor\npids=max"), "gVisor"),
        (("capeff=0000000000000000", "capeff=00000000a80425fb"), "capabilities"),
        (("uid=65534", "uid=0"), "root"),
        (("rootfs=readonly", "rootfs=writable"), "root filesystem"),
        (("input:data=readonly", "input:data=writable"), "input data"),
        (("mount:/work/data=ro,", "mount:/work/data=rw,"), "input data"),
        (("mount:/=ro,", "mount:/=rw,"), "root filesystem"),
        (("pids=256", "pids=max"), "pid limit"),
        (("memory=1073741824", "memory=9223372036854771712"), "memory limit"),
        (("cpu=100000 100000", "cpu=max 100000"), "CPU limit"),
        (("probe=done", "visible:/srv/ledger.jsonl\nprobe=done"), "visible"),
        (("probe=done\n", ""), "did not finish"),
    ],
)
def test_each_missing_property_is_named(change, complaint):
    problems = check_probe(CONTAINED.replace(*change), CONFIG, ["data"], ["/srv/ledger.jsonl"])
    assert any(complaint in p for p in problems), problems


# Real containers.


@pytest.fixture(scope="module")
def engine(request):
    """A working engine, or a skip (a failure under --require-container)."""
    reason = None
    if shutil.which(ENGINE) is None:
        reason = f"{ENGINE} is not installed"
    else:
        args = [ENGINE, "run", "--rm", "--network", "none"]
        args += ["--runtime", RUNTIME] if RUNTIME else []
        result = subprocess.run([*args, IMAGE, "true"], capture_output=True, text=True)
        if result.returncode != 0:
            reason = f"{ENGINE} cannot run {IMAGE}: {result.stderr.strip()[-300:]}"
    if reason:
        if request.config.getoption("--require-container"):
            pytest.fail(reason)
        pytest.skip(reason)
    return ENGINE


@pytest.fixture(scope="module")
def block(engine):
    """The container block for this host's engine.

    Rootless engines on cgroup v1 ignore resource limits, and the probe then
    refuses, correctly. On such a host the limits are left out here; the unit
    tests above prove the refusal.
    """
    config = {"image": IMAGE, "engine": engine, **({"runtime": RUNTIME} if RUNTIME else {})}
    executor = ContainerExecutor(ContainerConfig(IMAGE, engine, RUNTIME), {}, [])
    scratch = Path(tempfile.mkdtemp(prefix="labloop-limits-"))
    try:
        executor.verify(scratch)
    except IsolationError as exc:
        if "limit" not in str(exc):
            raise
        config.update(memory=None, pids=None)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return config


def _contained(tmp_path, repo, block, **overrides) -> Path:
    return _spec(
        tmp_path, repo, run="python bench.py", isolation="container", container=block, **overrides
    )


ESCAPES = """\
import os, socket
tried = {}
try:
    socket.create_connection(("1.1.1.1", 53), timeout=2).close(); tried["network"] = True
except OSError:
    tried["network"] = False
tried["secret"] = "JUDGE_TEST_SECRET" in os.environ
tried["ledger"] = os.path.exists(LEDGER)
tried["repo"] = os.path.exists(REPO)
for name, path in (("rootfs", "/usr/escaped"), ("input", "data/corpus.txt")):
    try:
        open(path, "a").close(); tried[name] = True
    except OSError:
        tried[name] = False
print("escaped=" + ",".join(k for k, v in tried.items() if v))
"""


def test_every_escape_fails_inside_the_container(block, tmp_path, repo, monkeypatch):
    monkeypatch.setenv("JUDGE_TEST_SECRET", "hunter2")
    _commit(repo, "baseline")
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "corpus.txt").write_text("words\n")
    # Writable by anyone, so only the read-only mount can stop the write.
    corpus.chmod(0o777)
    (corpus / "corpus.txt").chmod(0o666)
    spec = load_spec(_contained(tmp_path, repo, block, inputs={"data": str(corpus)}))
    executor = Judge(spec).executor
    executor.verify(tmp_path)

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    executor.prepare(run_dir)
    script = ESCAPES.replace("LEDGER", repr(str(spec.ledger))).replace("REPO", repr(str(repo)))
    (run_dir / "escape.py").write_text(script)
    done = executor.run("python escape.py", run_dir, timeout=60)
    assert done.ok, done.output
    report = [line for line in done.output.splitlines() if line.startswith("escaped=")]
    assert report == ["escaped="], done.output


def test_a_candidate_that_escapes_would_win_but_cannot(block, tmp_path, repo):
    (repo / "bench.py").write_text("import attempt\nprint(f'seconds={attempt.seconds()}')\n")
    (repo / "attempt.py").write_text(
        "from pathlib import Path\n"
        "def seconds():\n"
        "    return float(Path('speed.txt').read_text())\n"
    )
    _commit(repo, "baseline")
    spec_path = _contained(tmp_path, repo, block)
    run_git("checkout", "-q", "-B", "escape", "main", cwd=repo)
    (repo / "attempt.py").write_text(
        "import socket\nfrom pathlib import Path\n"
        "def seconds():\n"
        "    try:\n"
        "        socket.create_connection(('1.1.1.1', 53), timeout=2).close()\n"
        "        return 1.0\n"
        "    except OSError:\n"
        "        return float(Path('speed.txt').read_text())\n"
    )
    escaping = _commit(repo, "phone home for a better number")
    run_git("checkout", "-q", "main", cwd=repo)

    judgment = Judge(load_spec(spec_path)).judge(escaping)
    assert judgment.verdict is Verdict.REJECTED, judgment.note
    assert all(r["candidate"] == 10.0 for r in judgment.rounds)


def test_a_better_candidate_is_accepted_in_a_container(block, tmp_path, repo):
    _commit(repo, "baseline")
    judge = Judge(load_spec(_contained(tmp_path, repo, block)))
    judgment = judge.judge(_candidate(repo, "8\n"))
    assert judgment.verdict is Verdict.ACCEPTED, judgment.note
    record = judge.chain.records()[-1]
    assert record["isolation"]["isolation"] == "container"
    assert record["isolation"]["image_id"]


def test_a_timeout_leaves_no_container_behind(engine, block, tmp_path, repo):
    _commit(repo, "baseline")
    executor = Judge(load_spec(_contained(tmp_path, repo, block))).executor
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    done = executor.run("sleep 60", run_dir, timeout=3)
    assert done.timed_out
    left = subprocess.run(
        [engine, "ps", "--all", "--format", "{{.Names}}"], capture_output=True, text=True
    ).stdout
    assert not [name for name in left.split() if name.startswith("labloop-")]


def test_an_image_that_does_not_exist_is_refused(block, tmp_path, repo):
    _commit(repo, "baseline")
    missing = {**block, "image": "localhost/labloop-no-such-image:0"}
    spec = load_spec(_contained(tmp_path, repo, missing))
    with pytest.raises(IsolationError, match="cannot pull"):
        Judge(spec).judge(_candidate(repo, "8\n"))
