"""Throwaway copies of a commit, built from git objects alone.

The judge never measures the agent's working tree, and it does not ask git
to check anything out either. ``git archive`` and ``checkout-index`` apply
the smudge, text-conversion and attribute rules that the repository's own
configuration names, and that configuration is the agent's to edit: a
``filter.*.smudge`` entry would run any command the agent liked, on the
judge's host, with the judge's permissions. So a snapshot is written by
listing the tree with ``ls-tree`` and reading each blob with ``cat-file``,
which run no filters and read no attributes.

Symbolic links are kept only when they point inside the snapshot. Submodules
are refused: their contents are not in the commit being judged.

Protected files are then copied in from the trusted commit over the
candidate's, so the evaluator that runs is always the trusted one, whatever
the candidate did to its own copy. Declared inputs are linked in last.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath

from .types import UsageError

__all__ = [
    "SnapshotError",
    "export",
    "link_inputs",
    "overlay",
    "real_parents",
    "remove_path",
    "resolve_commit",
    "tree_of",
]


class SnapshotError(RuntimeError):
    """A commit cannot be turned into a snapshot that is safe to measure."""


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=stdin,
        capture_output=True,
        env=_git_env(),
    )
    if result.returncode != 0:
        message = result.stderr.decode(errors="replace").strip()
        raise SnapshotError(f"git {args[0]} failed: {message}")
    return result.stdout


def resolve_commit(repo: Path, ref: str) -> str:
    """The full commit id that ``ref`` names, refusing anything that is not a commit."""
    if ref.startswith("-"):
        raise UsageError(f"{ref!r} is not a commit")
    try:
        out = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except SnapshotError:
        raise UsageError(f"{ref!r} does not name a commit in {repo}") from None
    return out.decode().strip()


def tree_of(repo: Path, commit: str) -> str:
    return _git(repo, "rev-parse", f"{commit}^{{tree}}").decode().strip()


def _safe_relative(path: str) -> PurePosixPath:
    rel = PurePosixPath(path)
    if rel.is_absolute() or any(part in ("..", "", ".git") for part in rel.parts):
        raise SnapshotError(f"refusing to write {path!r}: it is not a plain path in the tree")
    return rel


def export(repo: Path, commit: str, dest: Path) -> None:
    """Write the files of ``commit`` into the empty directory ``dest``."""
    listing = _git(repo, "ls-tree", "-r", "-z", "--full-tree", commit)
    entries: list[tuple[str, str, PurePosixPath]] = []
    for item in listing.split(b"\0"):
        if not item:
            continue
        meta, _, raw_path = item.partition(b"\t")
        mode, kind, oid = meta.decode().split(" ")
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if kind == "commit":
            raise SnapshotError(
                f"{path} is a submodule; its contents are not part of the commit judged"
            )
        if kind != "blob":
            raise SnapshotError(f"{path} has unexpected object type {kind}")
        entries.append((mode, oid, _safe_relative(path)))

    blobs = _read_blobs(repo, [oid for _, oid, _ in entries])
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    links: list[tuple[PurePosixPath, bytes]] = []
    for mode, oid, rel in entries:
        if mode == "120000":
            links.append((rel, blobs[oid]))
            continue
        target = root.joinpath(*rel.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blobs[oid])
        target.chmod(0o755 if mode == "100755" else 0o644)
    # Links last, so no file above is ever written through one.
    for rel, raw_target in links:
        link_target = raw_target.decode("utf-8", errors="surrogateescape")
        where = root.joinpath(*rel.parts)
        resolved = os.path.normpath(os.path.join(os.path.dirname(where), link_target))
        if os.path.isabs(link_target) or not (resolved + os.sep).startswith(str(root) + os.sep):
            raise SnapshotError(
                f"{rel} is a symbolic link to {link_target!r}, outside the snapshot"
            )
        where.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(link_target, where)


def _read_blobs(repo: Path, oids: Sequence[str]) -> dict[str, bytes]:
    unique = list(dict.fromkeys(oids))
    if not unique:
        return {}
    out = _git(repo, "cat-file", "--batch", stdin="".join(f"{o}\n" for o in unique).encode())
    blobs: dict[str, bytes] = {}
    position = 0
    for oid in unique:
        newline = out.index(b"\n", position)
        header = out[position:newline].decode().split(" ")
        if len(header) != 3 or header[0] != oid or header[1] != "blob":
            raise SnapshotError(f"git cat-file returned {' '.join(header)!r} for {oid}")
        size = int(header[2])
        start = newline + 1
        blobs[oid] = out[start : start + size]
        position = start + size + 1  # the newline after the content
    return blobs


def remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def real_parents(root: Path, rel: PurePosixPath) -> Path:
    """Make every directory above ``rel`` a real directory, never a link.

    Otherwise a candidate that replaced ``data/`` with a link elsewhere in its
    snapshot would have the trusted ``data/holdout`` written through the link.
    """
    current = root
    for part in rel.parts[:-1]:
        current = current / part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            current.unlink()
        current.mkdir(exist_ok=True)
    return root.joinpath(*rel.parts)


def overlay(trusted: Path, target: Path, patterns: Sequence[str]) -> list[str]:
    """Replace whatever ``target`` has at each protected pattern with ``trusted``'s.

    Returns the protected paths copied. A pattern that matches nothing in the
    trusted snapshot is refused: protecting a path that does not exist is a
    typo, and silently protecting nothing is how a measurement goes unguarded.
    """
    copied: list[str] = []
    for pattern in patterns:
        matches = sorted(trusted.glob(pattern))
        if not matches:
            raise UsageError(
                f"protected pattern {pattern!r} matches nothing in the trusted commit"
            )
        for doomed in sorted(target.glob(pattern), reverse=True):
            if doomed.is_symlink() or doomed.exists():
                remove_path(doomed)
        for source in matches:
            rel = PurePosixPath(source.relative_to(trusted).as_posix())
            destination = real_parents(target, rel)
            if destination.is_symlink() or destination.exists():
                remove_path(destination)
            if source.is_dir() and not source.is_symlink():
                shutil.copytree(source, destination, symlinks=True)
            else:
                shutil.copy2(source, destination, follow_symlinks=False)
            copied.append(rel.as_posix())
            # `import x` prefers a package x/ over a module x.py: a candidate
            # could leave the trusted x.py in place and shadow it.
            if rel.suffix == ".py":
                shadow = destination.with_suffix("")
                if not (trusted / rel.with_suffix("")).exists() and (
                    shadow.is_symlink() or shadow.exists()
                ):
                    remove_path(shadow)
    return copied


def link_inputs(target: Path, inputs: Mapping[str, Path]) -> None:
    """Link each declared input into the snapshot, replacing what the candidate put there."""
    for rel_path, source in inputs.items():
        rel = PurePosixPath(rel_path)
        destination = real_parents(target, rel)
        if destination.is_symlink() or destination.exists():
            remove_path(destination)
        os.symlink(source, destination)
