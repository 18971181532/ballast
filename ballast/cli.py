"""The command line, which is mostly a way to look at a journal.

Exit codes are part of the contract:

====  ==========================================================
  0   the run reached a good end (``succeeded``)
  1   the run reached a bad end (``failed``, ``compensated``, …)
  2   the spec, or the command line, is wrong
  3   the journal is wrong, or failed verification
 70   the run was stopped on purpose, at a named journal write
====  ==========================================================
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import __version__
from .activities import Registry, build_registry
from .chaos import sweep as run_sweep
from .clock import RealClock
from .engine import Engine, new_run_id
from .errors import BallastError, CrashInjected, JournalError, SpecError
from .ink import Ink, decide
from .journal import Fault, load as load_journal
from .render import runs_block, status_block, sweep_block, timeline
from .spec import Spec, load as load_spec
from .state import fold
from .verify import verify as verify_journal

CRASH_EXIT = 70


# -- helpers ---------------------------------------------------------------


def _utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", newline="\n")
        except Exception:  # pragma: no cover - a stream that cannot be reconfigured
            pass


def _store(args: argparse.Namespace) -> Path:
    return Path(getattr(args, "store", ".ballast")).expanduser().resolve()


def _pairs(values: List[str], what: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for item in values:
        if "=" not in item:
            raise SpecError(f"{what} expects K=V, not {item!r}")
        key, _, text = item.partition("=")
        key = key.strip()
        if not key:
            raise SpecError(f"{what} expects a name before '=', not {item!r}")
        out[key] = _coerce(text)
    return out


def _coerce(text: str) -> Any:
    if text in ("true", "false"):
        return text == "true"
    for cast in (int, float):
        try:
            value = cast(text)
        except ValueError:
            continue
        if str(value) == text:
            return value
    return text


def _options(args: argparse.Namespace, store: Path) -> Dict[str, Any]:
    options: Dict[str, Any] = {
        "store": str(store),
        "ledger": str(store / "ledger.jsonl"),
    }
    options.update(_pairs(getattr(args, "option", []), "--option"))
    return options


def _empty_journal(path: Path) -> bool:
    try:
        return not load_journal(path).records
    except JournalError:
        return False


def _run_dir(store: Path, run_id: str) -> Path:
    found = store / "runs" / run_id
    if not (found / "journal.jsonl").exists():
        raise BallastError(f"no run {run_id!r} in {store}", "store")
    return found


def _spec_copy(source: Path, target: Path) -> None:
    """Write the spec into the run directory, with its activity path pinned."""

    try:
        document = json.loads(source.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:  # pragma: no cover - load() reports this first
        raise SpecError(f"not valid JSON: {exc}", str(source)) from None
    activities = document.get("activities")
    if activities:
        resolved = Path(activities)
        if not resolved.is_absolute():
            resolved = source.parent / resolved
        document["activities"] = str(resolved.resolve())
    target.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _probe(registry: Registry) -> Optional[Mapping[str, Any]]:
    probe = registry.meta.get("probe")
    if callable(probe):
        try:
            return probe()
        except Exception:  # pragma: no cover - a demo hook must not break a run
            return None
    return None


def _state_json(state: Any, probe: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "run": state.run,
        "workflow": state.workflow,
        "status": state.status,
        "digest": state.digest,
        "records": state.records,
        "attempts": state.attempts,
        "effects": len(state.effects),
        "compensations": state.compensations,
        "detail": state.detail,
        "steps": {
            step_id: {
                "status": runtime.status,
                "attempts": runtime.attempts,
                "error": runtime.error,
            }
            for step_id, runtime in state.steps.items()
        },
    }
    if probe is not None:
        payload["external"] = {
            "entries": len(probe.get("keys") or ()),
            "calls": int(probe.get("calls") or 0),
        }
    return payload


def _report_state(state: Any, spec: Optional[Spec], registry: Optional[Registry], ink: Ink) -> None:
    print(status_block(state, spec, ink))
    probe = _probe(registry) if registry is not None else None
    if probe is not None:
        entries = len(probe.get("keys") or ())
        calls = int(probe.get("calls") or 0)
        avoided = max(0, calls - entries)
        tail = f" · {avoided} duplicate write{'s' if avoided != 1 else ''} absorbed" if avoided else ""
        print("  " + ink.dim(f"external: {entries} entries · {calls} calls{tail}"))


# -- commands --------------------------------------------------------------


def cmd_run(args: argparse.Namespace, ink: Ink) -> int:
    store = _store(args)
    source = Path(args.spec)
    spec = load_spec(source)
    run_id = args.run_id or new_run_id()
    directory = store / "runs" / run_id
    journal = directory / "journal.jsonl"
    if journal.exists() and not _empty_journal(journal):
        raise BallastError(f"run {run_id!r} already exists; try `ballast resume {run_id}`")

    directory.mkdir(parents=True, exist_ok=True)
    _spec_copy(source, directory / "spec.json")
    registry = build_registry(spec, _options(args, store))
    inputs = _pairs(args.input, "--input")

    engine = Engine(
        spec,
        journal,
        clock=RealClock(),
        registry=registry,
        run_id=run_id,
        inputs=inputs,
        seed=args.seed,
        fault=Fault(args.crash_at) if args.crash_at else None,
    )
    try:
        state = engine.execute()
    except CrashInjected as exc:
        print(
            f"ballast: stopped before journal write #{exc.write}; "
            f"{exc.write - 1} record(s) are on disk",
            file=sys.stderr,
        )
        print(f"ballast: resume with `ballast resume {run_id}`", file=sys.stderr)
        return CRASH_EXIT

    if args.json:
        print(json.dumps(_state_json(state, _probe(registry)), indent=2, ensure_ascii=False))
    else:
        _report_state(state, spec, registry, ink)
    return 0 if state.status == "succeeded" else 1


def cmd_resume(args: argparse.Namespace, ink: Ink) -> int:
    store = _store(args)
    directory = _run_dir(store, args.run_id)
    spec = load_spec(directory / "spec.json")
    registry = build_registry(spec, _options(args, store))
    engine = Engine(
        spec,
        directory / "journal.jsonl",
        clock=RealClock(),
        registry=registry,
        run_id=args.run_id,
        fault=Fault(args.crash_at) if args.crash_at else None,
    )
    try:
        state = engine.execute()
    except CrashInjected as exc:
        print(
            f"ballast: stopped before journal write #{exc.write}; resume again to finish",
            file=sys.stderr,
        )
        return CRASH_EXIT

    if args.json:
        print(json.dumps(_state_json(state, _probe(registry)), indent=2, ensure_ascii=False))
    else:
        _report_state(state, spec, registry, ink)
    return 0 if state.status == "succeeded" else 1


def cmd_status(args: argparse.Namespace, ink: Ink) -> int:
    store = _store(args)
    directory = _run_dir(store, args.run_id)
    spec = load_spec(directory / "spec.json")
    state = fold(load_journal(directory / "journal.jsonl").records)
    if args.json:
        print(json.dumps(_state_json(state), indent=2, ensure_ascii=False))
    else:
        print(status_block(state, spec, ink))
    return 0


def cmd_log(args: argparse.Namespace, ink: Ink) -> int:
    store = _store(args)
    directory = _run_dir(store, args.run_id)
    records = load_journal(directory / "journal.jsonl").records
    if args.json:
        print(json.dumps([record.as_dict() for record in records], indent=2, ensure_ascii=False))
    else:
        print(timeline(records, ink))
    return 0


def cmd_verify(args: argparse.Namespace, ink: Ink) -> int:
    store = _store(args)
    directory = _run_dir(store, args.run_id)
    if args.spec:
        spec = load_spec(Path(args.spec))
    elif (directory / "spec.json").exists():
        spec = load_spec(directory / "spec.json")
    else:
        spec = None
    report = verify_journal(directory / "journal.jsonl", spec)
    if args.json:
        print(
            json.dumps(
                {"ok": report.ok, "problems": report.problems, "notes": report.notes, "stats": report.stats},
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        if report.ok:
            print(ink.ok("ok") + " · " + report.summary())
        else:
            print(ink.bad("rejected"))
            for problem in report.problems:
                print("  " + ink.bad("✗") + " " + problem)
        for note in report.notes:
            print("  " + ink.dim("· " + note))
    return 0 if report.ok else 3


def cmd_crash(args: argparse.Namespace, ink: Ink) -> int:
    store = _store(args)
    source = Path(args.spec)
    spec = load_spec(source)
    run_id = new_run_id()
    directory = store / "runs" / run_id
    directory.mkdir(parents=True, exist_ok=True)
    _spec_copy(source, directory / "spec.json")
    registry = build_registry(spec, _options(args, store))
    journal = directory / "journal.jsonl"

    try:
        Engine(
            spec,
            journal,
            clock=RealClock(),
            registry=registry,
            run_id=run_id,
            inputs=_pairs(args.input, "--input"),
            seed=args.seed,
            fault=Fault(args.at),
        ).execute()
    except CrashInjected as exc:
        print(f"crashed before write #{exc.write} · {exc.write - 1} records on disk", file=sys.stderr)
    else:
        raise BallastError(f"the run finished in fewer than {args.at} writes; nothing to crash")

    if not args.resume:
        print(f"ballast: `ballast resume {run_id}` to finish", file=sys.stderr)
        return CRASH_EXIT

    state = Engine(
        spec,
        journal,
        clock=RealClock(),
        registry=registry,
        run_id=run_id,
    ).execute()
    _report_state(state, spec, registry, ink)
    return 0 if state.status == "succeeded" else 1


def cmd_sweep(args: argparse.Namespace, ink: Ink) -> int:
    store = _store(args)
    spec = load_spec(Path(args.spec))
    inputs = _pairs(args.input, "--input")
    root = Path(tempfile.mkdtemp(dir=_mkdir(store / "sweep"), prefix="s-"))

    def make_env(directory: Path) -> Tuple[Registry, Any]:
        options = _options(args, store)
        options["store"] = str(directory)
        options["ledger"] = str(directory / "external.jsonl")
        registry = build_registry(spec, options)
        return registry, registry.meta.get("probe", lambda: {})

    report = run_sweep(spec, root, make_env, inputs=inputs, seed=args.seed)
    if args.json:
        print(
            json.dumps(
                {
                    "ok": report.ok,
                    "writes": report.writes,
                    "identical": report.identical,
                    "points": [
                        {
                            "at": point.at,
                            "status": point.status,
                            "attempts": point.attempts,
                            "effects": point.effects,
                            "calls": point.calls,
                            "keys": point.keys,
                            "matches": point.matches,
                            "verified": point.verified,
                        }
                        for point in report.points
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        print(sweep_block(report, ink))
        print("  " + ink.dim(f"journals under {root}"))
    return 0 if report.ok else 1


def cmd_runs(args: argparse.Namespace, ink: Ink) -> int:
    store = _store(args)
    entries: List[Dict[str, Any]] = []
    runs = store / "runs"
    if runs.exists():
        for directory in sorted(runs.iterdir()):
            journal = directory / "journal.jsonl"
            if not journal.exists():
                continue
            try:
                state = fold(load_journal(journal).records)
            except JournalError:
                continue
            if not state.run:
                continue
            entries.append(
                {
                    "run": state.run,
                    "workflow": state.workflow,
                    "status": state.status,
                    "steps": len(state.steps),
                    "records": state.records,
                }
            )
    if args.json:
        print(json.dumps(entries, indent=2, ensure_ascii=False))
    else:
        print(runs_block(entries, ink))
    return 0


def cmd_demo(args: argparse.Namespace, ink: Ink) -> int:
    from .demo import run as run_demo

    return run_demo(_store(args), ink)


def cmd_version(args: argparse.Namespace, ink: Ink) -> int:
    print(f"ballast {__version__}")
    return 0


# -- parser ----------------------------------------------------------------


def _mkdir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--store", default=argparse.SUPPRESS, metavar="DIR", help="where runs live (default: .ballast)")
    common.add_argument(
        "--color",
        choices=["auto", "always", "never"],
        default=argparse.SUPPRESS,
        help="colour for humans (default: auto)",
    )

    parser = argparse.ArgumentParser(
        prog="ballast",
        description="Run a workflow so that a crash costs an attempt, never a duplicate effect.",
    )
    parser.add_argument("--version", action="version", version=f"ballast {__version__}")
    parser.add_argument("--store", default=".ballast", metavar="DIR", help="where runs live (default: .ballast)")
    parser.add_argument("--color", choices=["auto", "always", "never"], default="auto", help="colour for humans")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", parents=[common], help="start a new run")
    run.add_argument("spec")
    run.add_argument("--input", action="append", default=[], metavar="K=V", help="a value for $input.<name>")
    run.add_argument("--option", action="append", default=[], metavar="K=V", help="passed to the activity module")
    run.add_argument("--run-id", default="")
    run.add_argument("--seed", type=int, default=0)
    run.add_argument("--crash-at", type=int, default=None, metavar="N", help="stop before journal write N")
    run.add_argument("--json", action="store_true")
    run.set_defaults(func=cmd_run)

    resume = sub.add_parser("resume", parents=[common], help="finish a run from its journal")
    resume.add_argument("run_id")
    resume.add_argument("--option", action="append", default=[], metavar="K=V")
    resume.add_argument("--crash-at", type=int, default=None, metavar="N")
    resume.add_argument("--json", action="store_true")
    resume.set_defaults(func=cmd_resume)

    status = sub.add_parser("status", parents=[common], help="what the journal says")
    status.add_argument("run_id")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    log = sub.add_parser("log", parents=[common], help="every record, in order")
    log.add_argument("run_id")
    log.add_argument("--json", action="store_true")
    log.set_defaults(func=cmd_log)

    check = sub.add_parser("verify", parents=[common], help="check a journal against its spec")
    check.add_argument("run_id")
    check.add_argument("--spec", default="", help="a spec file to compare the journal's digest with")
    check.add_argument("--json", action="store_true")
    check.set_defaults(func=cmd_verify)

    crash = sub.add_parser("crash", parents=[common], help="stop a run at a named write, then finish it")
    crash.add_argument("spec")
    crash.add_argument("--at", type=int, required=True, metavar="N")
    crash.add_argument("--input", action="append", default=[], metavar="K=V")
    crash.add_argument("--option", action="append", default=[], metavar="K=V")
    crash.add_argument("--seed", type=int, default=0)
    crash.add_argument("--no-resume", dest="resume", action="store_false")
    crash.set_defaults(func=cmd_crash, resume=True)

    sweep = sub.add_parser("sweep", parents=[common], help="crash at every write, compare every outcome")
    sweep.add_argument("spec")
    sweep.add_argument("--input", action="append", default=[], metavar="K=V")
    sweep.add_argument("--option", action="append", default=[], metavar="K=V")
    sweep.add_argument("--seed", type=int, default=7)
    sweep.add_argument("--json", action="store_true")
    sweep.set_defaults(func=cmd_sweep)

    runs = sub.add_parser("runs", parents=[common], help="list the runs in this store")
    runs.add_argument("--json", action="store_true")
    runs.set_defaults(func=cmd_runs)

    demo = sub.add_parser("demo", parents=[common], help="run the two example orders and the crash sweep")
    demo.set_defaults(func=cmd_demo)

    version = sub.add_parser("version", parents=[common], help="print the version")
    version.set_defaults(func=cmd_version)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    _utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    ink = Ink(decide(args.color))
    try:
        return int(args.func(args, ink))
    except SpecError as exc:
        print(f"ballast: {exc}", file=sys.stderr)
        return exc.exit_code
    except JournalError as exc:
        print(f"ballast: {exc}", file=sys.stderr)
        return exc.exit_code
    except BallastError as exc:
        print(f"ballast: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:  # pragma: no cover - interactive
        print("ballast: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
