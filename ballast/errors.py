"""Every failure carries a place.

A durable runtime fails for unglamorous reasons: a spec that names a step that
does not exist, a journal whose fifth line is not a record, an activity that
returned a value nobody can serialise.  ``"invalid input"`` is not a diagnosis,
so each error below knows *where* it happened and what the reader should look
at.  The exit codes are part of the CLI contract and are tested.
"""

from __future__ import annotations

from typing import Any, Optional


class BallastError(Exception):
    """Base class for everything this package raises on purpose."""

    exit_code = 1

    def __init__(self, message: str, where: Optional[str] = None) -> None:
        self.message = message
        self.where = where
        super().__init__(f"{where}: {message}" if where else message)


class SpecError(BallastError):
    """The workflow description is wrong, and we can point at the field."""

    exit_code = 2


class JournalError(BallastError):
    """The journal is not a journal: torn, out of sequence, or inconsistent."""

    exit_code = 3


class VerificationError(BallastError):
    """A journal that parsed cleanly still failed one of the checks."""

    exit_code = 3


class Fatal(Exception):
    """Raise inside an activity to say: another attempt will not help.

    The engine retries exceptions by default, because most failures in a
    distributed system are transient.  A declined card is not one of them.
    """


class CrashInjected(BaseException):
    """The simulated death of the process.

    It derives from :class:`BaseException` on purpose: ``except Exception`` in
    an activity, in the retry logic, or in a user's helper must not be able to
    swallow the crash.  A crash that can be caught is not a crash.
    """

    def __init__(self, write: int) -> None:
        self.write = write
        super().__init__(f"simulated crash before journal write #{write}")


def describe(exc: BaseException) -> str:
    """A one-line description of an activity failure, stable enough to record."""

    text = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {text}" if text else name


def jsonable_problem(value: Any) -> Optional[str]:
    """Return why ``value`` cannot go into a journal, or ``None`` if it can."""

    import json

    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        return str(exc)
    return None
