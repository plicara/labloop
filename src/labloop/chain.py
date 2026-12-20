"""An append-only record whose every line names the hash of the line before.

The judge's ledger is the only source of truth for what was accepted, so it
must be evident when it has been edited. Each record carries ``prev``: the
SHA-256 of the exact bytes of the previous line, or null for the first. An
edit, a deletion or an insertion anywhere breaks every later link, and
reading the chain refuses to go on.

This makes tampering evident, not impossible: anyone who can write the file
can rewrite the whole chain. Keep the ledger where the agent cannot write,
which the judge spec enforces for the agent's own repository.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

__all__ = ["Chain", "ChainBrokenError"]


class ChainBrokenError(RuntimeError):
    """The record was edited, truncated or is not a chain."""


def _digest(line: bytes) -> str:
    return hashlib.sha256(line).hexdigest()


class Chain:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _lines(self) -> list[bytes]:
        if not self.path.exists():
            return []
        data = self.path.read_bytes()
        if not data:
            return []
        if not data.endswith(b"\n"):
            raise ChainBrokenError(
                f"{self.path} ends in a partial line; a write was cut off or the file "
                "was edited. Inspect it before judging anything else against it."
            )
        return data[:-1].split(b"\n")

    def records(self) -> list[dict[str, Any]]:
        """Every record, after checking each link. Raises on the first break."""
        records: list[dict[str, Any]] = []
        previous: str | None = None
        for number, line in enumerate(self._lines(), start=1):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                raise ChainBrokenError(f"{self.path} line {number} is not JSON") from None
            if not isinstance(record, dict) or record.get("prev", "missing") != previous:
                raise ChainBrokenError(
                    f"{self.path} line {number} does not follow line {number - 1}: "
                    "the record was edited, reordered or truncated"
                )
            records.append(record)
            previous = _digest(line)
        return records

    def append(self, record: dict[str, Any]) -> dict[str, Any]:
        """Link ``record`` to the last line and write it durably. Returns it as written."""
        lines = self._lines()
        self.records()  # refuse to extend a broken chain
        linked = {**record, "prev": _digest(lines[-1]) if lines else None}
        line = json.dumps(linked, sort_keys=True, allow_nan=False).encode()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("ab") as handle:
            handle.write(line + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        return linked
