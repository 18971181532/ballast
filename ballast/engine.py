"""The engine: a loop that is allowed to be interrupted anywhere.

The loop has one invariant and no exceptions to it — **every change to the
world is a record, and the record lands before the change is acted upon**.  A
crash is therefore not a special case in this file.  It is the absence of
further records, and :func:`ballast.state.fold` turns that absence into the
state the next process starts from.

That is why the engine never mutates its own state directly.  ``_emit`` appends
and folds; the fold is the only writer.  A live run and a recovered run go
through the same code, so "works after a crash" is not a second implementation
that can rot — it is the only implementation.
"""

from __future__ import annotations

import random
import secrets
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .activities import Context, Registry
from .clock import Clock, RealClock
from .errors import BallastError, Fatal, JournalError, SpecError, describe
from .journal import Fault, Journal, load
from .spec import Spec, resolve_args
from .state import (
    COMPENSATED,
    COMPENSATING,
    COMPENSATION_FAILED,
    FAILED,
    NEW,
    PENDING,
    RUNNING,
    SKIPPED,
    SUCCEEDED,
    TERMINAL_STEP,
    RunState,
    fold,
)

Action = Tuple[Any, ...]


def new_run_id() -> str:
    return "r-" + secrets.token_hex(4)


class Engine:
    """Runs one spec into one journal."""

    def __init__(
        self,
        spec: Spec,
        journal_path: Path,
        *,
        clock: Optional[Clock] = None,
        registry: Optional[Registry] = None,
        run_id: str = "",
        inputs: Optional[Mapping[str, Any]] = None,
        seed: int = 0,
        fault: Optional[Fault] = None,
        note: Optional[Any] = None,
    ) -> None:
        self.spec = spec
        self.journal_path = Path(journal_path)
        self.clock = clock or RealClock()
        self.registry = registry or Registry()
        self.run_id = run_id
        self.inputs = dict(inputs or {})
        self.seed = int(seed)
        self.fault = fault
        self.note = note
        self.journal: Optional[Journal] = None
        self.state = RunState()

    # -- public ----------------------------------------------------------

    def execute(self) -> RunState:
        """Bring the journal to a terminal state, doing as little as possible."""

        # Before the first record: a spec that names an activity nobody
        # registered is a mistake worth refusing while the journal is still
        # empty, rather than after a run_started that can never finish.
        self._check_registry()
        loaded = load(self.journal_path)
        self.state = fold(loaded.records)
        self.journal = Journal(self.journal_path, fault=self.fault)
        try:
            if self.state.status == NEW:
                self._start()
            else:
                self._resume()
            self._loop()
            return self.state
        finally:
            self.journal.close()
            self.journal = None

    # -- setup -----------------------------------------------------------

    def _start(self) -> None:
        if not self.run_id:
            self.run_id = new_run_id()
        self._emit(
            "run_started",
            run=self.run_id,
            workflow=self.spec.name,
            digest=self.spec.digest(),
            input=self.inputs,
            seed=self.seed,
        )

    def _resume(self) -> None:
        if self.run_id and self.state.run != self.run_id:
            raise SpecError(
                f"this journal belongs to run {self.state.run!r}, not {self.run_id!r}",
                str(self.journal_path),
            )
        self.run_id = self.state.run
        if self.state.digest != self.spec.digest():
            raise SpecError(
                "the spec has changed since this run started "
                f"(journal {self.state.digest}, spec {self.spec.digest()}); "
                "resuming would mix two workflows in one history",
                str(self.journal_path),
            )

    def _check_registry(self) -> None:
        wanted: List[str] = []
        for step in self.spec.steps:
            wanted.append(step.activity)
            if step.compensate:
                wanted.append(step.compensate)
        self.registry.require(wanted, self.spec.source or "spec")

    # -- the loop --------------------------------------------------------

    def _loop(self) -> None:
        while not self.state.terminal:
            if self.state.status == "compensating":
                self._saga()
                continue
            action = self._decide()
            kind = action[0]
            if kind == "attempt":
                self._attempt(action[1])
            elif kind == "skip":
                self._emit("step_skipped", step=action[1], reason=f"needs {action[2]}")
            elif kind == "abort":
                self._abort(action[1])
            elif kind == "wait":
                seconds = float(action[1])
                if seconds <= 0:  # pragma: no cover - _decide never returns this
                    raise BallastError("the engine asked to wait for no time")
                self.clock.sleep(seconds)
            elif kind == "finish":
                self._emit("run_finished", status=SUCCEEDED, detail="")
            else:  # pragma: no cover - _decide has five shapes
                raise BallastError(f"unknown action {kind!r}")

    def _decide(self) -> Action:
        state = self.state

        # 1. A required step that failed (or was skipped because something it
        #    needed failed) ends the run.  Checking this first is what makes a
        #    failure visible even while other branches are still retrying.
        for step_id in self.spec.order:
            found = state.steps.get(step_id)
            if found is None:
                continue
            if found.status in (FAILED, SKIPPED) and not self.spec.step(step_id).optional:
                return ("abort", step_id)

        # 2. An attempt that started and never reported.  The process died
        #    somewhere inside it, so it is replayed under its own number: the
        #    retry budget was granted for *failures*, and a crash is not one.
        for step_id in self.spec.order:
            found = state.steps.get(step_id)
            if found and found.status == RUNNING and found.retry_at is None:
                return ("attempt", step_id)

        # 3. A retry whose time has come, before any new work: the longer a
        #    transient failure waits, the less transient it becomes.
        now = self.clock.now()
        for step_id in self.spec.order:
            found = state.steps.get(step_id)
            if found and found.status == RUNNING and found.retry_at is not None:
                if found.retry_at <= now:
                    return ("attempt", step_id)

        # 4. New work, in declaration order.  Declaration order is the
        #    tie-break, so two runs of the same spec schedule identically.
        for step_id in self.spec.order:
            if state.status_of(step_id) != PENDING:
                continue
            needs = self.spec.step(step_id).needs
            if all(state.status_of(need) == SUCCEEDED for need in needs):
                return ("attempt", step_id)

        # 5. Anything whose dependencies are dead is dead too.
        for step_id in self.spec.order:
            if state.status_of(step_id) != PENDING:
                continue
            for need in self.spec.step(step_id).needs:
                if state.status_of(need) in (FAILED, SKIPPED):
                    return ("skip", step_id, need)

        # 6. Nothing to do, nothing waiting: the run is done.
        if all(state.status_of(step_id) in TERMINAL_STEP for step_id in self.spec.order):
            return ("finish",)

        # 7. Nothing to do *yet*.
        waits = [
            step.retry_at - now
            for step in state.steps.values()
            if step.status == RUNNING and step.retry_at is not None
        ]
        if waits:
            return ("wait", min(waits))

        raise BallastError("the engine cannot make progress; this is a bug")  # pragma: no cover

    # -- one attempt -----------------------------------------------------

    def _attempt(self, step_id: str) -> None:
        step = self.spec.step(step_id)
        running = self.state.steps.get(step_id)
        if running is not None and running.status == RUNNING and running.retry_at is None:
            attempt = running.attempts
        else:
            attempt = (running.attempts if running is not None else 0) + 1
        args = resolve_args(step.args, self.state.input, f"steps[{step_id}]")

        self._emit("attempt_started", step=step_id, attempt=attempt)
        ctx = self._context(step_id, attempt)
        try:
            value = self.registry.get(step.activity).fn(ctx, **args)
        except BallastError:
            raise
        except Fatal as exc:
            self._emit(
                "attempt_failed",
                step=step_id,
                attempt=attempt,
                error=describe(exc),
                kind="fatal",
            )
        except Exception as exc:
            if attempt < step.retry.max:
                delay = self._delay(step.retry, step_id, attempt)
                self._emit(
                    "attempt_failed",
                    step=step_id,
                    attempt=attempt,
                    error=describe(exc),
                    kind="retry",
                    delay=delay,
                )
            else:
                self._emit(
                    "attempt_failed",
                    step=step_id,
                    attempt=attempt,
                    error=describe(exc),
                    kind="fatal",
                )
        else:
            self._emit("step_succeeded", step=step_id, attempt=attempt, result=value)

    def _delay(self, retry: Any, step_id: str, attempt: int) -> float:
        seconds = min(retry.backoff * (2 ** (attempt - 1)), retry.cap)
        if retry.jitter and seconds:
            rng = random.Random(f"{self.state.seed}:{step_id}:{attempt}")
            seconds *= 1.0 - retry.jitter * rng.random()
        return round(seconds, 6)

    # -- the unwind ------------------------------------------------------

    def _saga_plan(self) -> List[str]:
        """Succeeded steps that declared an undo, newest first."""

        return [
            step_id
            for step_id in reversed(self.state.order)
            if self.spec.step(step_id).compensate
        ]

    def _abort(self, step_id: str) -> None:
        found = self.state.step(step_id)
        detail = f"step {step_id} {found.status}: {found.error}"
        if self._saga_plan():
            self._saga()
        else:
            self._emit("run_finished", status=FAILED, detail=detail)

    def _saga(self) -> None:
        plan = self._saga_plan()
        # An undo that started and never reported comes first: the unwind is
        # ordered, and finishing an older one before it would claim an order
        # the journal does not have.
        target = next(
            (
                step_id
                for step_id in plan
                if self.state.status_of(step_id) in (SUCCEEDED, COMPENSATING)
            ),
            None,
        )
        if target is None:
            residue = [
                step_id
                for step_id in plan
                if self.state.status_of(step_id) == COMPENSATION_FAILED
            ]
            detail = self._failure_detail()
            if residue:
                detail = f"{detail}; could not undo: {', '.join(residue)}"
            self._emit(
                "run_finished",
                status=COMPENSATION_FAILED if residue else COMPENSATED,
                detail=detail,
            )
            return

        step = self.spec.step(target)
        self._emit("compensation_started", step=target)
        ctx = self._context(target, self.state.step(target).attempts)
        try:
            value = self.registry.get(step.compensate).fn(ctx, self.state.step(target).result)
        except Exception as exc:
            self._emit("compensation_failed", step=target, error=describe(exc))
        else:
            self._emit("compensation_succeeded", step=target, result=value)

    def _failure_detail(self) -> str:
        for step_id in self.spec.order:
            found = self.state.steps.get(step_id)
            if found and found.status in (FAILED, SKIPPED) and not self.spec.step(step_id).optional:
                return f"step {step_id} {found.status}: {found.error}"
        return "run aborted"

    # -- plumbing --------------------------------------------------------

    def _context(self, step_id: str, attempt: int) -> Context:
        def commit(key: str, value: Any) -> None:
            if key in self.state.effects:
                raise BallastError(
                    f"effect key {key!r} was already committed",
                    f"step {step_id}",
                )
            owner = self.state.effect_owner.get(key)
            if owner and owner != step_id:
                raise BallastError(
                    f"effect key {key!r} belongs to step {owner!r}",
                    f"step {step_id}",
                )
            self._emit("effect_committed", key=key, step=step_id, value=value)

        return Context(
            run=self.state.run,
            step=step_id,
            attempt=attempt,
            inputs=self.state.input,
            seed=self.state.seed,
            clock=self.clock,
            effects=self.state.effects,
            owners=self.state.effect_owner,
            commit=commit,
            note=self.note,
        )

    def _emit(self, record_type: str, **fields: Any) -> None:
        assert self.journal is not None
        record = self.journal.append(record_type, self.clock.now(), **fields)
        try:
            self.state.apply(record)
        except JournalError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            raise JournalError(str(exc), f"record {record.seq}") from None
