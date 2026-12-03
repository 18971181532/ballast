"""ballast — a durable execution engine that cannot be talked out of its journal.

The public surface is small on purpose: a :class:`Spec`, a :class:`Registry` of
activities, and an :class:`Engine` that turns one into the other through an
append-only journal.  Everything else — the CLI, the crash sweep, the renderer
— is built on those three.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .activities import Activity, Context, Registry, build_registry
from .chaos import SweepReport, sweep
from .clock import Clock, ManualClock, RealClock
from .engine import Engine, new_run_id
from .errors import BallastError, CrashInjected, Fatal, JournalError, SpecError, VerificationError
from .journal import Fault, Journal, Record, load as load_journal
from .spec import Retry, Spec, Step, load as load_spec, parse as parse_spec
from .state import RunState, StepRuntime, fold
from .verify import Report, verify

__all__ = [
    "Activity",
    "BallastError",
    "Clock",
    "Context",
    "CrashInjected",
    "Engine",
    "Fatal",
    "Fault",
    "Journal",
    "JournalError",
    "ManualClock",
    "RealClock",
    "Record",
    "Registry",
    "Report",
    "Retry",
    "RunState",
    "Spec",
    "SpecError",
    "Step",
    "StepRuntime",
    "SweepReport",
    "VerificationError",
    "__version__",
    "build_registry",
    "fold",
    "load_journal",
    "load_spec",
    "new_run_id",
    "parse_spec",
    "sweep",
    "verify",
]
