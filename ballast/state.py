"""The journal, folded into a state.

Everything the engine believes is the result of applying committed records in
order.  There is no second path: while a run is in flight the engine appends a
record and then folds it, so the in-memory state and the state a fresh process
would recover are the same object by construction.  The engine cannot drift
from its journal, because it has no other source of truth.

The fold is strict.  An attempt that does not follow the previous one, a
success for a step that was not running, a record after the run has finished:
each is a :class:`JournalError` naming the record, not a silent correction.
A runtime that repairs its own history cannot be used to audit it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

from .errors import JournalError
from .journal import Record

PENDING = "pending"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
SKIPPED = "skipped"
COMPENSATING = "compensating"
COMPENSATED = "compensated"
COMPENSATION_FAILED = "compensation_failed"

STEP_STATUSES = frozenset(
    {PENDING, RUNNING, SUCCEEDED, FAILED, SKIPPED, COMPENSATING, COMPENSATED, COMPENSATION_FAILED}
)
TERMINAL_STEP = frozenset({SUCCEEDED, FAILED, SKIPPED, COMPENSATED, COMPENSATION_FAILED})

NEW = "new"
TERMINAL_RUN = frozenset({SUCCEEDED, FAILED, COMPENSATED, COMPENSATION_FAILED})


@dataclass
class StepRuntime:
    """What the journal says about one step."""

    id: str
    status: str = PENDING
    attempts: int = 0
    result: Any = None
    error: str = ""
    retry_at: Optional[float] = None
    compensated: bool = False

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STEP


@dataclass
class RunState:
    """What the journal says about the run."""

    run: str = ""
    workflow: str = ""
    digest: str = ""
    input: Dict[str, Any] = field(default_factory=dict)
    seed: int = 0
    status: str = NEW
    steps: Dict[str, StepRuntime] = field(default_factory=dict)
    order: List[str] = field(default_factory=list)
    compensation_order: List[str] = field(default_factory=list)
    effects: Dict[str, Any] = field(default_factory=dict)
    effect_owner: Dict[str, str] = field(default_factory=dict)
    started: float = 0.0
    finished: float = 0.0
    records: int = 0
    detail: str = ""

    # -- queries ---------------------------------------------------------

    def step(self, step_id: str) -> StepRuntime:
        return self.steps[step_id]

    def status_of(self, step_id: str) -> str:
        found = self.steps.get(step_id)
        return found.status if found else PENDING

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_RUN

    @property
    def attempts(self) -> int:
        return sum(step.attempts for step in self.steps.values())

    @property
    def compensations(self) -> int:
        return sum(1 for step in self.steps.values() if step.compensated)

    @property
    def duration(self) -> float:
        if not self.records:
            return 0.0
        return max(0.0, self.finished - self.started) if self.finished else 0.0

    # -- the fold --------------------------------------------------------

    def apply(self, record: Record) -> "RunState":
        if self.status in TERMINAL_RUN:
            raise JournalError(
                f"{record.type} arrives after the run already ended as {self.status}",
                f"record {record.seq}",
            )
        handler = _HANDLERS.get(record.type)
        if handler is None:  # pragma: no cover - the reader rejects unknown types
            raise JournalError(f"no handler for {record.type!r}", f"record {record.seq}")
        self.records += 1
        if record.type == "run_started":
            self._run_started(record)
        else:
            if self.status == NEW:
                raise JournalError("the first record of a run must be run_started", f"record {record.seq}")
            handler(self, record)
        return self

    # -- transitions -----------------------------------------------------

    def _run_started(self, record: Record) -> None:
        if self.status != NEW:
            raise JournalError("this journal already has a run_started", f"record {record.seq}")
        self.run = str(record["run"])
        self.workflow = str(record["workflow"])
        self.digest = str(record["digest"])
        self.input = dict(record.get("input") or {})
        self.seed = int(record.get("seed") or 0)
        self.started = record.t
        self.status = RUNNING

    def _attempt_started(self, record: Record) -> None:
        step = self._step(record)
        attempt = self._int(record, "attempt")
        if step.status == PENDING:
            expected = step.attempts + 1
        elif step.status == RUNNING and step.retry_at is not None:
            expected = step.attempts + 1
        elif step.status == RUNNING:
            # The previous attempt of this number never reported an outcome:
            # the process died between "started" and "succeeded/failed".  That
            # attempt is replayed under its own number rather than charged as a
            # new one — a crash is not a failure, and must not spend the retry
            # budget the step was given.
            expected = step.attempts
        else:
            raise JournalError(
                f"step {step.id!r} cannot start attempt {attempt} while {step.status}",
                f"record {record.seq}",
            )
        if attempt != expected:
            raise JournalError(
                f"step {step.id!r} expected attempt {expected}, not {attempt}",
                f"record {record.seq}",
            )
        step.attempts = max(step.attempts, attempt)
        step.status = RUNNING
        step.retry_at = None

    def _attempt_failed(self, record: Record) -> None:
        step = self._step(record)
        attempt = self._int(record, "attempt")
        kind = str(record.get("kind") or "")
        if step.status != RUNNING or step.retry_at is not None:
            raise JournalError(
                f"step {step.id!r} is not in the middle of an attempt", f"record {record.seq}"
            )
        if attempt != step.attempts:
            raise JournalError(
                f"failure of attempt {attempt} but {step.attempts} was started",
                f"record {record.seq}",
            )
        if kind not in ("retry", "fatal"):
            raise JournalError(f"unknown failure kind {kind!r}", f"record {record.seq}")
        step.error = str(record.get("error") or "")
        if kind == "retry":
            delay = float(record.get("delay") or 0.0)
            if delay < 0:
                raise JournalError("a retry cannot be scheduled in the past", f"record {record.seq}")
            step.retry_at = record.t + delay
        else:
            step.status = FAILED
            step.retry_at = None

    def _step_succeeded(self, record: Record) -> None:
        step = self._step(record)
        attempt = self._int(record, "attempt")
        if step.status != RUNNING or step.retry_at is not None:
            raise JournalError(
                f"step {step.id!r} succeeded without a live attempt", f"record {record.seq}"
            )
        if attempt != step.attempts:
            raise JournalError(
                f"success of attempt {attempt} but {step.attempts} was started",
                f"record {record.seq}",
            )
        step.status = SUCCEEDED
        step.result = record.get("result")
        step.error = ""
        if step.id not in self.order:
            self.order.append(step.id)

    def _step_skipped(self, record: Record) -> None:
        step = self._step(record)
        if step.status != PENDING:
            raise JournalError(
                f"step {step.id!r} cannot be skipped while {step.status}", f"record {record.seq}"
            )
        step.status = SKIPPED
        step.error = str(record.get("reason") or "")

    def _effect_committed(self, record: Record) -> None:
        key = str(record["key"])
        if not key:
            raise JournalError("an effect needs a key", f"record {record.seq}")
        if key in self.effects:
            raise JournalError(
                f"effect {key!r} was already committed; a key may be spent once",
                f"record {record.seq}",
            )
        step = self._step(record)
        if step.status not in (RUNNING, COMPENSATING):
            raise JournalError(
                f"effect {key!r} claims step {step.id!r}, which is {step.status}",
                f"record {record.seq}",
            )
        self.effects[key] = record.get("value")
        self.effect_owner[key] = step.id

    def _compensation_started(self, record: Record) -> None:
        step = self._step(record)
        if step.status == COMPENSATING:
            # The undo was interrupted between "started" and its outcome.  It
            # is replayed, not restarted: the order of the unwind is a promise.
            return
        if step.status != SUCCEEDED:
            raise JournalError(
                f"cannot compensate {step.id!r} while {step.status}; only a success can be undone",
                f"record {record.seq}",
            )
        step.status = COMPENSATING
        self.compensation_order.append(step.id)
        self.status = "compensating"

    def _compensation_succeeded(self, record: Record) -> None:
        step = self._step(record)
        if step.status != COMPENSATING:
            raise JournalError(
                f"compensation of {step.id!r} succeeded without starting", f"record {record.seq}"
            )
        step.status = COMPENSATED
        step.compensated = True
        step.result = record.get("result")

    def _compensation_failed(self, record: Record) -> None:
        step = self._step(record)
        if step.status != COMPENSATING:
            raise JournalError(
                f"compensation of {step.id!r} failed without starting", f"record {record.seq}"
            )
        step.status = COMPENSATION_FAILED
        step.compensated = True
        step.error = str(record.get("error") or "")

    def _run_finished(self, record: Record) -> None:
        status = str(record.get("status") or "")
        if status not in TERMINAL_RUN:
            raise JournalError(f"a run cannot finish as {status!r}", f"record {record.seq}")
        if status == SUCCEEDED and any(step.status == RUNNING for step in self.steps.values()):
            raise JournalError(
                "a run cannot succeed with an attempt still in flight", f"record {record.seq}"
            )
        if status == COMPENSATED and any(step.status == COMPENSATING for step in self.steps.values()):
            raise JournalError(
                "a run cannot finish compensated while a compensation is open", f"record {record.seq}"
            )
        self.status = status
        self.finished = record.t
        self.detail = str(record.get("detail") or "")

    # -- helpers ---------------------------------------------------------

    def _step(self, record: Record) -> StepRuntime:
        step_id = record.get("step")
        if not isinstance(step_id, str) or not step_id:
            raise JournalError(f"{record.type} names no step", f"record {record.seq}")
        found = self.steps.get(step_id)
        if found is None:
            if record.type not in ("attempt_started", "step_skipped"):
                raise JournalError(
                    f"step {step_id!r} appears in {record.type} before it ever started",
                    f"record {record.seq}",
                )
            found = StepRuntime(id=step_id)
            self.steps[step_id] = found
        return found

    def _int(self, record: Record, key: str) -> int:
        value = record.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise JournalError(f"{key} must be a positive integer, not {value!r}", f"record {record.seq}")
        return value


_HANDLERS = {
    "run_started": RunState._run_started,
    "attempt_started": RunState._attempt_started,
    "attempt_failed": RunState._attempt_failed,
    "step_succeeded": RunState._step_succeeded,
    "step_skipped": RunState._step_skipped,
    "effect_committed": RunState._effect_committed,
    "compensation_started": RunState._compensation_started,
    "compensation_succeeded": RunState._compensation_succeeded,
    "compensation_failed": RunState._compensation_failed,
    "run_finished": RunState._run_finished,
}


def fold(records: List[Record]) -> RunState:
    """Apply every record, in order, and return the resulting state."""

    state = RunState()
    for record in records:
        state.apply(record)
    return state
