"""A second opinion about a journal.

``verify`` does not re-run the engine.  Re-running would be circular: if the
engine has a bug, a verifier built out of the engine has the same bug.  Instead
it reads the records, folds them with the (shared, deliberately small) reducer,
and then checks properties the engine never looks at:

* the last record is a ``run_finished``, and nothing follows it;
* every compensation appears, in exactly the reverse order of the successes
  it undoes — a saga that unwinds out of order leaves the wrong residue;
* a ``compensated`` run has no open compensation, and a ``failed`` run has none
  at all;
* the spec that produced the journal names the same steps the journal does.

A journal can be internally consistent and still be a lie, so the honest way to
say this is: *verify checks what a journal can be checked against*.  The rest
is the crash sweep, which attacks the engine from the outside.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .errors import JournalError
from .journal import Record, load
from .spec import Spec
from .state import (
    COMPENSATED,
    COMPENSATION_FAILED,
    FAILED,
    RUNNING,
    SKIPPED,
    SUCCEEDED,
    TERMINAL_RUN,
    fold,
)


@dataclass
class Report:
    ok: bool = True
    problems: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    stats: Dict[str, Any] = field(default_factory=dict)

    def fail(self, message: str) -> None:
        self.ok = False
        self.problems.append(message)

    def note(self, message: str) -> None:
        self.notes.append(message)

    def summary(self) -> str:
        if not self.ok:
            return f"journal rejected: {len(self.problems)} problem(s)"
        bits = [
            f"{self.stats.get('records', 0)} records",
            f"{self.stats.get('steps', 0)} steps",
            f"{self.stats.get('attempts', 0)} attempts",
            f"{self.stats.get('effects', 0)} effects",
            f"{self.stats.get('compensations', 0)} compensations",
        ]
        return "journal ok · " + " · ".join(bits) + f" · {self.stats.get('status', '?')}"


def _check_times(records: List[Record], report: Report) -> None:
    previous = None
    for record in records:
        if previous is not None and record.t < previous - 1e-9:
            report.fail(
                f"record #{record.seq} went back in time ({record.t:.6f} < {previous:.6f})"
            )
            return
        previous = record.t


def _check_spec(records: List[Record], spec: Spec, state: Any, report: Report) -> None:
    if state.digest != spec.digest():
        report.fail(
            f"this journal was written by spec {state.digest}, "
            f"but {spec.source or 'the given spec'} is {spec.digest()}"
        )
    known = set(spec.ids)
    unknown = sorted(set(state.steps) - known)
    if unknown:
        report.fail(f"step {unknown[0]!r} is in the journal but not in the spec")

    expected_plan = [
        step_id for step_id in reversed(state.order) if spec.step(step_id).compensate
    ]
    actual: List[str] = []
    replayed_undos = 0
    for record in records:
        if record.type != "compensation_started":
            continue
        step_id = record["step"]
        if actual and actual[-1] == step_id:
            replayed_undos += 1  # an undo the process died inside
            continue
        actual.append(step_id)
    if state.status in (COMPENSATED, COMPENSATION_FAILED):
        if actual != expected_plan:
            report.fail(
                "compensations did not unwind the run in reverse order: "
                f"expected {expected_plan or ['nothing']}, found {actual or ['nothing']}"
            )
    elif actual:
        report.fail("a run that did not give up recorded compensations")
    if replayed_undos:
        report.note(f"{replayed_undos} compensation(s) were replayed where the process had died")

    if state.status == SUCCEEDED:
        for step_id in spec.ids:
            step = spec.step(step_id)
            found = state.status_of(step_id)
            if step.optional:
                continue
            if found != SUCCEEDED:
                report.fail(
                    f"the run says succeeded, but required step {step_id!r} is {found}"
                )
                break

    in_flight = [
        step_id
        for step_id, runtime in state.steps.items()
        if runtime.status == RUNNING and not spec.step(step_id).optional
    ]
    if in_flight:
        report.fail(
            f"required step {in_flight[0]!r} was still running when the run ended"
        )


def verify(path: Path, spec: Optional[Spec] = None) -> Report:
    """Check a journal.  Never raises for a bad journal; the report says why."""

    report = Report()
    try:
        loaded = load(path)
    except JournalError as exc:
        return Report(ok=False, problems=[str(exc)])

    if not loaded.records:
        return Report(ok=False, problems=[f"{path}: the journal is empty"])

    try:
        state = fold(loaded.records)
    except JournalError as exc:
        return Report(ok=False, problems=[str(exc)])

    stats = report.stats
    stats.update(
        records=len(loaded.records),
        steps=len(state.steps),
        attempts=state.attempts,
        effects=len(state.effects),
        compensations=state.compensations,
        status=state.status,
        run=state.run,
        workflow=state.workflow,
        digest=state.digest,
        duration=round(state.finished - state.started, 6) if state.finished else 0.0,
    )
    if loaded.torn:
        report.note(
            f"{loaded.torn} bytes of a torn final write were ignored; the run continued from "
            f"record #{len(loaded.records)}"
        )

    starts: Dict[tuple, int] = {}
    for record in loaded.records:
        if record.type == "attempt_started":
            key = (record["step"], record["attempt"])
            starts[key] = starts.get(key, 0) + 1
    replayed = sum(count - 1 for count in starts.values())
    if replayed:
        report.note(f"{replayed} attempt(s) were replayed where the process had died")

    if state.status not in TERMINAL_RUN:
        report.fail(f"the run never finished; it is still {state.status}")
        return report
    if loaded.records[-1].type != "run_finished":
        report.fail("the last record is not run_finished, yet the run is terminal")

    _check_times(loaded.records, report)

    if state.status == FAILED and state.compensations:
        report.fail("a failed run recorded compensations; it should have unwound or refused")
    if state.status == COMPENSATED and any(
        runtime.status == "compensating" for runtime in state.steps.values()
    ):
        report.fail("the run says compensated, but a compensation never finished")
    if state.status == COMPENSATION_FAILED and not any(
        runtime.status == COMPENSATION_FAILED for runtime in state.steps.values()
    ):
        report.fail("the run says compensation_failed, but no compensation failed")

    skipped = [sid for sid, runtime in state.steps.items() if runtime.status == SKIPPED]
    if skipped and spec is None:
        report.note(f"{len(skipped)} step(s) were skipped and no spec was given to judge them")

    if spec is not None:
        _check_spec(loaded.records, spec, state, report)

    return report
