"""The workflow description, and everything wrong with it.

A spec is JSON, and this module is deliberately unforgiving about it.  Unknown
keys are rejected rather than ignored, because a misspelled ``compensate`` does
not produce an error at three in the morning — it produces a run that claims to
have unwound and did not.  Every rejection names the exact path:
``steps[2].retry.max``.

The digest is computed over a *normalised* form, with defaults filled in and
keys sorted.  Two specs that mean the same thing therefore hash the same, and a
resume can tell "the same workflow" from "a workflow that happens to share a
name".
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .errors import SpecError

_NAME_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
_TOP_KEYS = {"name", "version", "activities", "steps", "description"}
_STEP_KEYS = {"id", "activity", "args", "needs", "retry", "compensate", "optional", "description"}
_RETRY_KEYS = {"max", "backoff", "cap", "jitter"}


@dataclass(frozen=True)
class Retry:
    """How many times, and how long to wait between them.

    ``backoff`` doubles per attempt and is capped.  ``jitter`` is deterministic:
    it is derived from the run's seed and the attempt number, so a replay makes
    the same "random" choice a live run did.
    """

    max: int = 1
    backoff: float = 0.0
    cap: float = 30.0
    jitter: float = 0.0


@dataclass(frozen=True)
class Step:
    id: str
    activity: str
    args: Mapping[str, Any] = field(default_factory=dict)
    needs: Tuple[str, ...] = ()
    retry: Retry = field(default_factory=Retry)
    compensate: Optional[str] = None
    optional: bool = False
    description: str = ""


@dataclass(frozen=True)
class Spec:
    name: str
    version: int
    steps: Tuple[Step, ...]
    activities: str = ""
    description: str = ""
    source: str = ""
    order: Tuple[str, ...] = field(init=False, repr=False, compare=False, default=())
    _index: Dict[str, Step] = field(init=False, repr=False, compare=False, default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "order", tuple(step.id for step in self.steps))
        object.__setattr__(self, "_index", {step.id: step for step in self.steps})

    def step(self, step_id: str) -> Step:
        try:
            return self._index[step_id]
        except KeyError:
            raise SpecError(f"no step named {step_id!r}", self.source or "spec") from None

    @property
    def ids(self) -> Tuple[str, ...]:
        return self.order

    def digest(self) -> str:
        """A short fingerprint of what this spec *means*."""

        canonical = {
            "name": self.name,
            "version": self.version,
            "steps": [
                {
                    "id": step.id,
                    "activity": step.activity,
                    "args": step.args,
                    "needs": list(step.needs),
                    "retry": {
                        "max": step.retry.max,
                        "backoff": step.retry.backoff,
                        "cap": step.retry.cap,
                        "jitter": step.retry.jitter,
                    },
                    "compensate": step.compensate,
                    "optional": step.optional,
                }
                for step in self.steps
            ],
        }
        blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# -- reading ---------------------------------------------------------------


def _fail(where: str, message: str) -> None:
    raise SpecError(message, where)


def _object(value: Any, where: str, allowed: set) -> Dict[str, Any]:
    if not isinstance(value, dict):
        _fail(where, f"expected an object, found {type(value).__name__}")
    unknown = sorted(set(value) - allowed)
    if unknown:
        _fail(where, f"unknown key {unknown[0]!r}")
    return value


def _string(value: Any, where: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(where, f"expected a string, found {type(value).__name__}")
    if not value and not allow_empty:
        _fail(where, "expected a non-empty string")
    return value


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(where, f"expected a number, found {type(value).__name__}")
    if value != value or value in (float("inf"), float("-inf")):
        _fail(where, "expected a finite number")
    return float(value)


def _count(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(where, f"expected an integer, found {type(value).__name__}")
    return value


def _name(value: Any, where: str) -> str:
    text = _string(value, where)
    if not set(text) <= _NAME_OK:
        bad = sorted(set(text) - _NAME_OK)[0]
        _fail(where, f"{bad!r} is not allowed in a name; use letters, digits, '_', '.', '-'")
    return text


def _retry(value: Any, where: str) -> Retry:
    if value is None:
        return Retry()
    raw = _object(value, where, _RETRY_KEYS)
    maximum = _count(raw["max"], f"{where}.max") if "max" in raw else 1
    if maximum < 1:
        _fail(f"{where}.max", "a step must be attempted at least once")
    backoff = _number(raw["backoff"], f"{where}.backoff") if "backoff" in raw else 0.0
    if backoff < 0:
        _fail(f"{where}.backoff", "cannot be negative")
    cap = _number(raw["cap"], f"{where}.cap") if "cap" in raw else 30.0
    if cap < 0:
        _fail(f"{where}.cap", "cannot be negative")
    jitter = _number(raw["jitter"], f"{where}.jitter") if "jitter" in raw else 0.0
    if not 0.0 <= jitter < 1.0:
        _fail(f"{where}.jitter", "must be in [0, 1)")
    return Retry(max=maximum, backoff=backoff, cap=cap, jitter=jitter)


def _step(value: Any, index: int, top: str) -> Step:
    where = f"steps[{index}]"
    raw = _object(value, where, _STEP_KEYS)
    for required in ("id", "activity"):
        if required not in raw:
            _fail(where, f"missing {required!r}")

    step_id = _name(raw["id"], f"{where}.id")
    activity = _string(raw["activity"], f"{where}.activity")

    args = raw.get("args") or {}
    if not isinstance(args, dict):
        _fail(f"{where}.args", f"expected an object, found {type(args).__name__}")

    needs_raw = raw.get("needs") or []
    if not isinstance(needs_raw, list):
        _fail(f"{where}.needs", "expected a list of step ids")
    needs: List[str] = []
    for position, need in enumerate(needs_raw):
        name = _name(need, f"{where}.needs[{position}]")
        if name in needs:
            _fail(f"{where}.needs[{position}]", f"{name!r} is listed twice")
        needs.append(name)

    compensate = raw.get("compensate")
    if compensate is not None:
        compensate = _string(compensate, f"{where}.compensate")

    optional = raw.get("optional", False)
    if not isinstance(optional, bool):
        _fail(f"{where}.optional", f"expected true or false, found {type(optional).__name__}")

    description = raw.get("description", "")
    if description:
        description = _string(description, f"{where}.description")

    return Step(
        id=step_id,
        activity=activity,
        args=args,
        needs=tuple(needs),
        retry=_retry(raw.get("retry"), f"{where}.retry"),
        compensate=compensate,
        optional=optional,
        description=description,
    )


def _check_graph(steps: Tuple[Step, ...], where: str) -> None:
    index = {step.id: step for step in steps}
    for step in steps:
        for need in step.needs:
            if need not in index:
                _fail(f"{where}.steps", f"step {step.id!r} needs {need!r}, which does not exist")
            if need == step.id:
                _fail(f"{where}.steps", f"step {step.id!r} needs itself")

    colour: Dict[str, int] = {}
    stack: List[str] = []

    def visit(step_id: str) -> None:
        colour[step_id] = 1
        stack.append(step_id)
        for need in index[step_id].needs:
            state = colour.get(need, 0)
            if state == 1:
                start = stack.index(need)
                cycle = stack[start:] + [need]
                _fail(f"{where}.steps", "dependency cycle: " + " -> ".join(cycle))
            if state == 0:
                visit(need)
        stack.pop()
        colour[step_id] = 2

    for step in steps:
        if colour.get(step.id, 0) == 0:
            visit(step.id)


def parse(document: Any, where: str = "spec") -> Spec:
    raw = _object(document, where, _TOP_KEYS)
    for required in ("name", "steps"):
        if required not in raw:
            _fail(where, f"missing {required!r}")

    name = _name(raw["name"], f"{where}.name")
    version = _count(raw.get("version", 1), f"{where}.version")
    if version < 1:
        _fail(f"{where}.version", "must be 1 or greater")

    steps_raw = raw["steps"]
    if not isinstance(steps_raw, list) or not steps_raw:
        _fail(f"{where}.steps", "expected a non-empty list")

    steps = tuple(_step(value, index, where) for index, value in enumerate(steps_raw))
    seen: Dict[str, int] = {}
    for index, step in enumerate(steps):
        if step.id in seen:
            _fail(
                f"{where}.steps[{index}].id",
                f"{step.id!r} is already used by steps[{seen[step.id]}]",
            )
        seen[step.id] = index
    _check_graph(steps, where)

    activities = raw.get("activities", "")
    if activities:
        activities = _string(activities, f"{where}.activities")
    description = raw.get("description", "")
    if description:
        description = _string(description, f"{where}.description")

    return Spec(
        name=name,
        version=version,
        steps=steps,
        activities=activities,
        description=description,
        source=where,
    )


def load(path: Path) -> Spec:
    """Read a spec from disk, keeping the path for error messages."""

    path = Path(path)
    if not path.exists():
        raise SpecError("no such file", str(path))
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SpecError(f"not valid JSON: {exc}", str(path)) from None
    try:
        spec = parse(document, where=str(path))
    except SpecError as exc:
        # A field path on its own ("steps[2].retry.max") is not much use when
        # the command line accepted a file name; put the file in front of it.
        if exc.where and exc.where != str(path):
            raise SpecError(exc.message, f"{path}: {exc.where}") from None
        raise
    object.__setattr__(spec, "source", str(path))
    return spec


# -- arguments -------------------------------------------------------------


def resolve_args(args: Mapping[str, Any], inputs: Mapping[str, Any], where: str) -> Dict[str, Any]:
    """Replace ``$input.x`` with the value the run was started with."""

    def walk(value: Any, path: str) -> Any:
        if isinstance(value, str):
            if value == "$input":
                return dict(inputs)
            if value.startswith("$input."):
                key = value[len("$input.") :]
                if key not in inputs:
                    _fail(path, f"the run was not given {key!r}")
                return inputs[key]
            if value.startswith("$") and len(value) > 1 and (value[1].isalpha() or value[1] == "_"):
                # Looks like a reference but is not one we know: a typo here
                # would otherwise reach the activity as a literal string.
                _fail(path, f"unknown reference {value!r}; only $input.<name> is understood")
            return value
        if isinstance(value, dict):
            return {k: walk(v, f"{path}.{k}") for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v, f"{path}[{i}]") for i, v in enumerate(value)]
        return value

    return {key: walk(value, f"{where}.args.{key}") for key, value in args.items()}
