"""Shared scaffolding: a temporary directory and a rig that runs a spec."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ballast.activities import Registry
from ballast.clock import ManualClock
from ballast.engine import Engine
from ballast.journal import Journal
from ballast.spec import Spec, parse


class Case(unittest.TestCase):
    """A test with its own directory, so nothing leaks between tests."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ballast-test-")
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def path(self, name: str = "journal.jsonl") -> Path:
        return self.dir / name


def spec_of(steps: Sequence[Dict[str, Any]], name: str = "test", version: int = 1) -> Spec:
    return parse({"name": name, "version": version, "steps": list(steps)})


def registry_of(activities: Dict[str, Any]) -> Registry:
    registry = Registry()
    for key, fn in activities.items():
        registry.add(key, fn)
    return registry


_COUNTER = {"n": 0}


class Rig:
    """One spec, one registry, one clock, one journal — and a way to resume it."""

    def __init__(
        self,
        case: Case,
        steps: Sequence[Dict[str, Any]],
        activities: Dict[str, Any],
        inputs: Optional[Dict[str, Any]] = None,
        seed: int = 11,
        name: str = "test",
    ) -> None:
        _COUNTER["n"] += 1
        self.case = case
        self.spec = spec_of(steps, name=name)
        self.registry = registry_of(activities)
        self.clock = ManualClock()
        self.path = case.dir / f"journal-{_COUNTER['n']}.jsonl"
        self.inputs = dict(inputs or {})
        self.seed = seed

    def engine(self, **kwargs: Any) -> Engine:
        options: Dict[str, Any] = dict(
            clock=self.clock,
            registry=self.registry,
            inputs=self.inputs,
            seed=self.seed,
            run_id="r-rig",
        )
        options.update(kwargs)
        return Engine(self.spec, self.path, **options)

    def run(self, **kwargs: Any) -> Any:
        return self.engine(**kwargs).execute()

    def reopen(self, **kwargs: Any) -> Any:
        """A fresh clock at the journal's last timestamp — a new process."""

        from ballast.journal import load

        records = load(self.path).records
        start = records[-1].t if records else 0.0
        self.clock = ManualClock(start)
        return self.run(**kwargs)


def write_journal(path: Path, rows: Iterable[Sequence[Any]]) -> Path:
    """Write records directly, for tests that need a journal the engine would not make."""

    with Journal(path) as journal:
        for kind, when, fields in rows:
            journal.append(kind, when, **fields)
    return path


def always(value: Any):
    def activity(ctx: Any, *args: Any, **kwargs: Any) -> Any:
        return value

    return activity


def flaky(times: int, value: Any = "ok", message: str = "transient"):
    """Fail the first ``times`` calls, then succeed.  Not crash-safe on purpose."""

    seen = {"n": 0}

    def activity(ctx: Any, *args: Any, **kwargs: Any) -> Any:
        seen["n"] += 1
        if seen["n"] <= times:
            raise RuntimeError(message)
        return value

    return activity


def by_attempt(fail_on: Sequence[int], value: Any = "ok"):
    """Fail on the given attempt numbers — stable across a resume, unlike a counter."""

    def activity(ctx: Any, *args: Any, **kwargs: Any) -> Any:
        if ctx.attempt in fail_on:
            raise RuntimeError(f"attempt {ctx.attempt} said no")
        return value

    return activity


def simple_steps(*ids: str) -> List[Dict[str, Any]]:
    steps = []
    for index, name in enumerate(ids):
        step: Dict[str, Any] = {"id": name, "activity": name}
        if index:
            step["needs"] = [ids[index - 1]]
        steps.append(step)
    return steps
