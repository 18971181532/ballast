"""Turning a journal into something a person can read.

Nothing here decides anything.  If a line looks wrong, the bug is upstream —
the renderer's job is to make the journal legible enough that you can see it.
Padding is applied before colour, never after: an ANSI escape is invisible to
the eye and very visible to ``str.ljust``.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .chaos import SweepReport
from .ink import Ink
from .journal import Record
from .spec import Spec
from .state import RunState

_SYMBOL = {
    "pending": "·",
    "running": "…",
    "succeeded": "✓",
    "failed": "✗",
    "skipped": "–",
    "compensating": "↻",
    "compensated": "↺",
    "compensation_failed": "⚠",
}

_WORD = {
    "pending": "pending",
    "running": "running",
    "succeeded": "succeeded",
    "failed": "failed",
    "skipped": "skipped",
    "compensating": "undoing",
    "compensated": "compensated",
    "compensation_failed": "undo failed",
}


def _paint(ink: Ink, status: str, text: str) -> str:
    if status == "succeeded":
        return ink.ok(text)
    if status in ("failed", "compensation_failed"):
        return ink.bad(text)
    if status in ("compensated", "compensating", "skipped"):
        return ink.warn(text)
    return ink.dim(text)


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def status_block(state: RunState, spec: Optional[Spec], ink: Ink) -> str:
    """The tree: one line per step, plus the numbers that matter."""

    order = list(spec.ids) if spec else list(state.steps)
    if not state.run:
        return ink.dim("no records")

    lines: List[str] = [f"{state.workflow or 'run'} · {state.run} · " + _paint(ink, state.status, state.status)]

    rows: List[List[str]] = []
    for step_id in order:
        runtime = state.steps.get(step_id)
        status = runtime.status if runtime else "pending"
        activity = spec.step(step_id).activity if spec else ""
        attempts = runtime.attempts if runtime else 0
        word = _WORD.get(status, status)
        if state.terminal and status == "pending":
            word = "not reached"
        rows.append(
            [
                _paint(ink, status, _SYMBOL.get(status, "?")),
                step_id,
                activity,
                _plural(attempts, "attempt") if attempts else "—",
                _paint(ink, status, word),
            ]
        )
    if rows:
        w_id = max(len(row[1]) for row in rows)
        w_act = max(len(row[2]) for row in rows)
        w_att = max(len(row[3]) for row in rows)
        for symbol, step_id, activity, attempts, word in rows:
            lines.append(f"  {symbol} {step_id:<{w_id}}  {activity:<{w_act}}  {attempts:<{w_att}}  {word}")

    numbers = [
        _plural(len(state.steps), "step"),
        _plural(state.attempts, "attempt"),
        _plural(len(state.effects), "effect"),
        _plural(state.compensations, "compensation"),
        _plural(state.records, "record"),
    ]
    if state.finished:
        numbers.append(f"{state.finished - state.started:.2f}s")
    lines.append("  " + ink.dim(" · ".join(numbers)))
    if state.detail:
        lines.append("  " + ink.dim(state.detail))
    return "\n".join(lines)


def timeline(records: Sequence[Record], ink: Ink) -> str:
    """The journal, one line per record, in the order it was committed."""

    if not records:
        return ink.dim("no records")
    origin = records[0].t
    rows = [
        (str(record.seq), f"{record.t - origin:.3f}", record.type, _detail(record))
        for record in records
    ]
    w_seq = max(len(row[0]) for row in rows)
    w_time = max(len(row[1]) for row in rows)
    w_type = max(len(row[2]) for row in rows)
    lines = [ink.dim(f"  {'#':>{w_seq}}  {'t':<{w_time}}  {'record':<{w_type}}  detail")]
    for seq, when, kind, detail in rows:
        painted_kind = _paint(ink, _status_of(kind), f"{kind:<{w_type}}")
        lines.append(f"  {seq:>{w_seq}}  {ink.dim(f'{when:<{w_time}}')}  {painted_kind}  {detail}")
    return "\n".join(lines)


def _status_of(kind: str) -> str:
    if kind in ("step_succeeded", "compensation_succeeded", "run_finished"):
        return "succeeded"
    if kind in ("attempt_failed", "compensation_failed"):
        return "failed"
    if kind == "step_skipped":
        return "skipped"
    return "pending"


def _detail(record: Record) -> str:
    kind = record.type
    if kind == "run_started":
        return f"{record['workflow']} {record['run']} · spec {record['digest']}"
    if kind == "attempt_started":
        return f"{record['step']} #{record['attempt']}"
    if kind == "attempt_failed":
        tail = f"retry in {record['delay']:g}s" if record.get("kind") == "retry" else "no retry"
        return f"{record['step']} #{record['attempt']} · {tail} · {record['error']}"
    if kind == "step_succeeded":
        return f"{record['step']} #{record['attempt']}"
    if kind == "step_skipped":
        return f"{record['step']} · {record['reason']}"
    if kind == "effect_committed":
        return f"{record['key']} · by {record['step']}"
    if kind == "compensation_started":
        return str(record["step"])
    if kind == "compensation_succeeded":
        return str(record["step"])
    if kind == "compensation_failed":
        return f"{record['step']} · {record['error']}"
    if kind == "run_finished":
        return str(record["status"]) + (f" · {record['detail']}" if record.get("detail") else "")
    return ""


def sweep_block(report: SweepReport, ink: Ink) -> str:
    """Crash points, one row each, with the clean run first for comparison."""

    rows: List[Sequence[Any]] = []
    if report.baseline is not None:
        base = report.baseline
        rows.append(("clean", base.status, base.attempts, base.effects, base.calls, base.keys, True, True))
    for point in report.points:
        rows.append(
            (
                point.label,
                point.status,
                point.attempts,
                point.effects,
                point.calls,
                point.keys,
                point.matches,
                point.verified,
            )
        )
    if not rows:
        return ink.dim("no crash points")

    header = ("crash", "status", "attempts", "effects", "ledger", "verdict")
    w = [
        max(len(header[0]), max(len(str(row[0])) for row in rows)),
        max(len(header[1]), max(len(str(row[1])) for row in rows)),
        len(header[2]),
        len(header[3]),
        len(header[4]),
        len(header[5]),
    ]
    lines = [
        "  "
        + ink.dim(
            f"{header[0]:>{w[0]}}  {header[1]:<{w[1]}}  {header[2]:>{w[2]}}  "
            f"{header[3]:>{w[3]}}  {header[4]:>{w[4]}}  {header[5]}"
        )
    ]
    for crash, status, attempts, effects, calls, keys, matches, verified in rows:
        if matches and verified:
            verdict = ink.ok("ok")
        elif not matches:
            verdict = ink.bad("differs")
        else:
            verdict = ink.bad("rejected")
        lines.append(
            f"  {str(crash):>{w[0]}}  {_paint(ink, str(status), f'{status:<{w[1]}}')}  "
            f"{attempts:>{w[2]}}  {effects:>{w[3]}}  {f'{calls}/{keys}':>{w[4]}}  {verdict}"
        )
    lines.append("  " + ink.dim(report.summary()))
    return "\n".join(lines)


def runs_block(entries: Iterable[Mapping[str, Any]], ink: Ink) -> str:
    rows = list(entries)
    if not rows:
        return ink.dim("no runs yet; try `ballast run specs/order.json`")
    w_run = max(len(str(row["run"])) for row in rows)
    w_wf = max(len(str(row["workflow"])) for row in rows)
    lines = []
    for row in rows:
        status = str(row["status"])
        lines.append(
            f"  {str(row['run']):<{w_run}}  {str(row['workflow']):<{w_wf}}  "
            f"{_paint(ink, status, f'{status:<12}')}  {row['steps']} steps  {row['records']} records"
        )
    return "\n".join(lines)
