"""An append-only journal, and the two rules that make it trustworthy.

The engine keeps no state in memory that the journal does not have.  Every
decision — this attempt started, this attempt failed, this value is committed —
is one line, flushed and fsynced before the engine acts on it.  Recovery is
therefore not a special mode: it is the ordinary fold over the lines that
survived.

Two rules do most of the work.

**Rule one: a record is committed only when its trailing newline is on disk.**
A process that dies mid-write leaves a partial line with no newline.  The
reader drops exactly that tail and reports how many bytes it dropped.  It never
guesses, and it never drops anything that is not at the end.

**Rule two: sequence numbers are contiguous from one.**  A gap means a record
was lost, and a lost record is not something a runtime may paper over.  The
reader refuses the whole file, because continuing from a hole would mean
inventing what was in it.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .errors import CrashInjected, JournalError

#: Every record type the engine may write.  Anything else is not a journal.
RECORD_TYPES = frozenset(
    {
        "run_started",
        "attempt_started",
        "attempt_failed",
        "step_succeeded",
        "step_skipped",
        "effect_committed",
        "compensation_started",
        "compensation_succeeded",
        "compensation_failed",
        "run_finished",
    }
)

_BASE_KEYS = ("seq", "type", "t")


@dataclass(frozen=True)
class Record:
    """One committed line."""

    seq: int
    type: str
    t: float
    data: Mapping[str, Any] = field(default_factory=dict)

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def __contains__(self, key: str) -> bool:
        return key in self.data

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"seq": self.seq, "type": self.type, "t": self.t}
        out.update(self.data)
        return out


@dataclass(frozen=True)
class Load:
    """What a reader found: the records, plus how much torn tail it ignored."""

    records: List[Record] = field(default_factory=list)
    torn: int = 0

    def __len__(self) -> int:
        return len(self.records)

    def __bool__(self) -> bool:
        return bool(self.records)


def _decode(obj: Any, where: str, line: int) -> Record:
    if not isinstance(obj, dict):
        raise JournalError(f"line {line} is not a JSON object", where)
    for key in _BASE_KEYS:
        if key not in obj:
            raise JournalError(f"line {line} has no {key!r}", where)
    kind = obj["type"]
    if kind not in RECORD_TYPES:
        raise JournalError(f"line {line} has unknown record type {kind!r}", where)
    seq = obj["seq"]
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise JournalError(f"line {line} has a bad sequence number {seq!r}", where)
    t = obj["t"]
    if not isinstance(t, (int, float)) or isinstance(t, bool):
        raise JournalError(f"line {line} has a bad time {t!r}", where)
    data = {k: v for k, v in obj.items() if k not in _BASE_KEYS}
    return Record(seq=seq, type=kind, t=float(t), data=data)


def load(path: Path) -> Load:
    """Read a journal, tolerating a torn final write and nothing else."""

    path = Path(path)
    if not path.exists():
        return Load()
    raw = path.read_bytes()
    if not raw:
        return Load()

    torn = 0
    if not raw.endswith(b"\n"):
        cut = raw.rfind(b"\n")
        torn = len(raw) if cut < 0 else len(raw) - (cut + 1)
        raw = b"" if cut < 0 else raw[: cut + 1]

    records: List[Record] = []
    for number, line in enumerate(raw.split(b"\n")[:-1], start=1):
        if not line.strip():
            raise JournalError(f"line {number} is empty; a journal has no blank lines", str(path))
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise JournalError(f"line {number} is not readable JSON: {exc}", str(path)) from None
        records.append(_decode(obj, str(path), number))

    for index, record in enumerate(records, start=1):
        if record.seq != index:
            raise JournalError(
                f"line {index} is record #{record.seq}; a journal must count 1, 2, 3 without holes",
                str(path),
            )
    return Load(records=records, torn=torn)


class Fault:
    """Where to die, expressed as a journal write.

    ``Fault(at=7)`` lets the first six writes land, then raises before the
    seventh.  It is the only crash mechanism in the project, which means every
    crash we claim to survive is a crash we can name.
    """

    def __init__(self, at: Optional[int] = None) -> None:
        self.at = at
        self.writes = 0

    def tick(self) -> None:
        self.writes += 1
        if self.at is not None and self.writes == self.at:
            raise CrashInjected(self.writes)

    def __repr__(self) -> str:
        return f"Fault(at={self.at!r}, writes={self.writes})"


class Journal:
    """A writer that cannot reorder, skip, or buffer a record."""

    def __init__(self, path: Path, fault: Optional[Fault] = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fault = fault
        existing = load(self.path)
        self._seq = len(existing.records)
        self._handle = open(self.path, "ab")
        self.writes = 0

    @property
    def seq(self) -> int:
        """The number of the last committed record."""

        return self._seq

    def append(self, record_type: str, t: float, **fields: Any) -> Record:
        if record_type not in RECORD_TYPES:
            raise JournalError(f"{record_type!r} is not a record type", str(self.path))
        if self.fault is not None:
            self.fault.tick()
        self.writes += 1
        self._seq += 1
        obj: Dict[str, Any] = {"seq": self._seq, "type": record_type, "t": round(float(t), 6)}
        obj.update(fields)
        try:
            line = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise JournalError(
                f"{record_type} carries a value that cannot be journaled: {exc}", str(self.path)
            ) from None
        self._handle.write(line.encode("utf-8") + b"\n")
        self._handle.flush()
        os.fsync(self._handle.fileno())
        return Record(seq=self._seq, type=record_type, t=float(t), data=fields)

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.close()

    def __enter__(self) -> "Journal":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()
