"""Activities, and the one rule that makes a side effect survivable.

An activity is an ordinary function that receives a :class:`Context` and the
step's arguments.  It may do anything — except talk to the outside world
without going through :meth:`Context.effect`.

``ctx.effect(key, fn)`` does three things in this order: it looks the key up in
the journal; if the key is there it returns the recorded value without calling
``fn`` at all; otherwise it calls ``fn(key)`` and commits the result before
returning.  The key is handed to ``fn`` on purpose.  A crash between "the
effect happened" and "the journal says so" is unavoidable — no library can make
two systems commit atomically — so the key is what the other side dedupes on.
The engine's promise is narrower and stronger than magic: **the key an attempt
sees is identical across every retry and every replay**, and a committed key is
never spent twice.
"""

from __future__ import annotations

import importlib.util
import random
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

from .errors import BallastError, SpecError
from .spec import Spec

ActivityFn = Callable[..., Any]


@dataclass(frozen=True)
class Activity:
    name: str
    fn: ActivityFn
    summary: str = ""
    effects: bool = False

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.fn(*args, **kwargs)


class Registry:
    """The activities a run is allowed to call."""

    def __init__(self) -> None:
        self._by_name: Dict[str, Activity] = {}
        #: Free-form slot for the activity module: a CLI or a sweep can read
        #: back the ledger it wired up without the engine knowing about it.
        self.meta: Dict[str, Any] = {}

    def add(
        self, name: str, fn: ActivityFn, summary: str = "", effects: bool = False
    ) -> Activity:
        if not name:
            raise ValueError("an activity needs a name")
        if name in self._by_name:
            raise ValueError(f"activity {name!r} is registered twice")
        activity = Activity(name=name, fn=fn, summary=summary, effects=effects)
        self._by_name[name] = activity
        return activity

    def activity(self, name: str, summary: str = "", effects: bool = False) -> Callable[[ActivityFn], ActivityFn]:
        """Decorator form: ``@registry.activity("payments.charge")``."""

        def register(fn: ActivityFn) -> ActivityFn:
            self.add(name, fn, summary=summary, effects=effects)
            return fn

        return register

    def get(self, name: str) -> Activity:
        try:
            return self._by_name[name]
        except KeyError:
            raise SpecError(f"no activity named {name!r}", "registry") from None

    def has(self, name: str) -> bool:
        return name in self._by_name

    def names(self) -> List[str]:
        return sorted(self._by_name)

    def __len__(self) -> int:
        return len(self._by_name)

    def require(self, names: Iterable[str], where: str = "spec") -> None:
        missing = sorted({name for name in names if name and name not in self._by_name})
        if missing:
            known = ", ".join(self.names()) or "none"
            raise SpecError(
                f"unknown activity {missing[0]!r}; this run has: {known}",
                where,
            )


@dataclass
class Context:
    """What an activity is allowed to know, and the only way out."""

    run: str
    step: str
    attempt: int
    inputs: Mapping[str, Any]
    seed: int
    clock: Any
    effects: Mapping[str, Any] = field(default_factory=dict)
    owners: Mapping[str, str] = field(default_factory=dict)
    commit: Optional[Callable[[str, Any], None]] = None
    note: Optional[Callable[[str], None]] = None
    _rng: Optional[random.Random] = field(default=None, repr=False)

    def now(self) -> float:
        return self.clock.now()

    def random(self) -> random.Random:
        """A generator seeded by (run, step, attempt).

        A replay of the same attempt draws the same numbers, which is what
        makes a re-executed activity reproducible.  A *retry* gets a fresh
        generator, because a second attempt that behaves exactly like the first
        is usually a second failure.
        """
        if self._rng is None:
            self._rng = random.Random(f"{self.seed}:{self.step}:{self.attempt}")
        return self._rng

    def effect(self, key: str, fn: Callable[[str], Any]) -> Any:
        if not key:
            raise ValueError("an effect needs a key")
        if key in self.effects:
            owner = self.owners.get(key)
            if owner is not None and owner != self.step:
                raise BallastError(
                    f"effect key {key!r} belongs to step {owner!r}, not {self.step!r}",
                    f"step {self.step}",
                )
            return self.effects[key]
        value = fn(key)
        if self.commit is None:  # pragma: no cover - a Context is built by the engine
            raise RuntimeError("this context cannot commit effects")
        self.commit(key, value)
        return self.effects[key]

    def log(self, message: str) -> None:
        if self.note is not None:
            self.note(f"[{self.step}] {message}")


def load_module(path: Path, name: str) -> ModuleType:
    """Import a file as a module, under a name that cannot collide."""

    path = Path(path)
    if not path.exists():
        raise SpecError("activity module does not exist", str(path))
    unique = f"ballast_activities_{abs(hash((str(path), name))):x}"
    spec = importlib.util.spec_from_file_location(unique, path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise SpecError("cannot import this file", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_registry(spec: Spec, options: Optional[Mapping[str, Any]] = None) -> Registry:
    """Load the spec's ``activities`` module and let it register itself."""

    if not spec.activities:
        raise SpecError(
            "no 'activities' module; a spec cannot run without one", spec.source or "spec"
        )
    base = Path(spec.source).parent if spec.source else Path.cwd()
    path = Path(spec.activities)
    if not path.is_absolute():
        path = base / path
    module = load_module(path, spec.name)
    register = getattr(module, "register", None)
    if not callable(register):
        raise SpecError("the activity module has no register(registry, options) function", str(path))
    registry = Registry()
    register(registry, dict(options or {}))
    return registry
