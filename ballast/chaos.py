"""Crash the run at every journal write, then check it did not notice.

The claim this project makes — a crash costs an attempt, never a duplicate
effect — is not something a code review can establish.  So the sweep enumerates
the crash points instead of sampling them: run once cleanly to learn how many
records a run writes, then replay the same run N times, dying before write 1,
before write 2, and so on, resuming each time and comparing the outcome.

Two things are compared, and they are different on purpose.

*Outcome* must be identical: the same terminal status, the same committed
effects, the same compensations in the same order, and the same entries in the
external ledger.

*Cost* is allowed to differ: a crash during an attempt throws that attempt
away, so the recovered run may take more attempts.  A runtime that hid that
would be lying about what a crash costs.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .activities import Registry
from .clock import ManualClock
from .engine import Engine
from .errors import CrashInjected
from .journal import Fault, load as load_journal
from .spec import Spec
from .state import RunState
from .verify import Report, verify

#: ``make_env(directory)`` builds a registry wired to an external system that
#: outlives the crash, and returns a probe describing that system's contents.
EnvFactory = Callable[[Path], Tuple[Registry, Callable[[], Mapping[str, Any]]]]


@dataclass(frozen=True)
class Point:
    at: Optional[int]
    status: str
    attempts: int
    effects: int
    compensations: int
    calls: int
    keys: int
    matches: bool
    verified: bool
    path: str = ""
    note: str = ""

    @property
    def label(self) -> str:
        return "clean" if self.at is None else str(self.at)


@dataclass
class SweepReport:
    baseline: Optional[Point] = None
    points: List[Point] = field(default_factory=list)
    writes: int = 0

    @property
    def ok(self) -> bool:
        return bool(self.points) and all(p.matches and p.verified for p in self.points)

    @property
    def identical(self) -> int:
        return sum(1 for point in self.points if point.matches)

    @property
    def verified(self) -> int:
        return sum(1 for point in self.points if point.verified)

    def summary(self) -> str:
        if not self.points:
            return "no crash points"
        return (
            f"{len(self.points)} crash points · "
            f"{self.identical}/{len(self.points)} identical outcomes · "
            f"{self.verified}/{len(self.points)} journals verified"
        )


def _effect_signature(state: RunState) -> Tuple[Tuple[str, str], ...]:
    return tuple(
        sorted((key, json.dumps(value, sort_keys=True, ensure_ascii=False)) for key, value in state.effects.items())
    )


def _signature(state: RunState, probe: Mapping[str, Any]) -> Tuple[Any, ...]:
    return (
        state.status,
        _effect_signature(state),
        tuple(state.compensation_order),
        tuple(probe.get("keys") or ()),
    )


def _run(
    spec: Spec,
    directory: Path,
    make_env: EnvFactory,
    *,
    inputs: Mapping[str, Any],
    seed: int,
    at: Optional[int],
) -> Tuple[RunState, Mapping[str, Any], Report, bool]:
    directory.mkdir(parents=True, exist_ok=True)
    registry, probe = make_env(directory)
    journal = directory / "journal.jsonl"

    def clock() -> ManualClock:
        """A virtual clock that resumes where the journal stopped.

        Starting it at zero again would make the recovered run look like it
        travelled backwards in time, which is exactly what ``verify`` refuses.
        """

        loaded = load_journal(journal)
        return ManualClock(loaded.records[-1].t if loaded.records else 0.0)

    crashed = False
    try:
        Engine(
            spec,
            journal,
            clock=clock(),
            registry=registry,
            run_id="r-sweep",
            inputs=inputs,
            seed=seed,
            fault=Fault(at=at),
        ).execute()
    except CrashInjected:
        crashed = True
    state = Engine(
        spec,
        journal,
        clock=clock(),
        registry=registry,
        run_id="r-sweep",
        inputs=inputs,
        seed=seed,
    ).execute()
    return state, probe(), verify(journal, spec), crashed


def sweep(
    spec: Spec,
    root: Path,
    make_env: EnvFactory,
    *,
    inputs: Optional[Mapping[str, Any]] = None,
    seed: int = 7,
    points: Optional[Sequence[int]] = None,
) -> SweepReport:
    """Die before every journal write the clean run made, and compare."""

    root = Path(root)
    inputs = dict(inputs or {})
    clean_state, clean_probe, clean_report, _ = _run(
        spec, root / "clean", make_env, inputs=inputs, seed=seed, at=None
    )
    baseline = Point(
        at=None,
        status=clean_state.status,
        attempts=clean_state.attempts,
        effects=len(clean_state.effects),
        compensations=clean_state.compensations,
        calls=int(clean_probe.get("calls") or 0),
        keys=len(clean_probe.get("keys") or ()),
        matches=True,
        verified=clean_report.ok,
        path=str(root / "clean" / "journal.jsonl"),
        note=clean_report.summary(),
    )
    report = SweepReport(baseline=baseline, writes=clean_state.records)
    wanted = list(points) if points is not None else list(range(1, clean_state.records + 1))
    reference = _signature(clean_state, clean_probe)

    for at in wanted:
        state, probe, check, crashed = _run(
            spec, root / f"at-{at}", make_env, inputs=inputs, seed=seed, at=at
        )
        matches = _signature(state, probe) == reference
        note = ""
        if not matches:
            note = "outcome differs from the clean run"
        elif not check.ok:
            note = check.problems[0]
        elif not crashed:
            note = "this point never crashed; the run was shorter than expected"
        report.points.append(
            Point(
                at=at,
                status=state.status,
                attempts=state.attempts,
                effects=len(state.effects),
                compensations=state.compensations,
                calls=int(probe.get("calls") or 0),
                keys=len(probe.get("keys") or ()),
                matches=matches,
                verified=check.ok,
                path=str(root / f"at-{at}" / "journal.jsonl"),
                note=note,
            )
        )
    return report
