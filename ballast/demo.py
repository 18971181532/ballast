"""Two orders and a crash sweep: the whole claim, in about two seconds.

The first order succeeds — after the payment gateway times out twice, which is
why its ``charge`` step has three attempts.  The second is refused by the
carrier, so the run unwinds: the charge is refunded and the stock is released,
in reverse order, and the customer is never told about a shipment that did not
happen.

Then the sweep kills the first order before every single journal write it made
and checks that all of them end the same way.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Tuple

from .activities import build_registry
from .chaos import sweep as run_sweep
from .clock import RealClock
from .engine import Engine
from .errors import BallastError
from .ink import Ink
from .render import status_block, sweep_block
from .spec import load as load_spec
from .verify import verify

INPUTS: Dict[str, Any] = {
    "order": "A-1042",
    "sku": "SKU-9",
    "qty": 2,
    "amount": 499.0,
    "address": "Hangzhou, CN",
    "email": "ops@example.com",
}


def _root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "specs" / "order.json").exists():
            return parent
    raise BallastError("the demo needs the checkout: specs/order.json was not found", "demo")


def _rule(title: str, ink: Ink) -> str:
    return ink.bold(f"── {title} " + "─" * max(4, 64 - len(title)))


def run(store: Path, ink: Ink, out: Any = None) -> int:
    out = out or sys.stdout
    root = _root()
    base = store / "demo"
    base.mkdir(parents=True, exist_ok=True)
    ok = True

    for name, expected in (("order", "succeeded"), ("order-bad", "compensated")):
        spec = load_spec(root / "specs" / f"{name}.json")
        directory = Path(tempfile.mkdtemp(dir=base, prefix=f"{name}-"))
        registry = build_registry(
            spec, {"store": str(directory), "ledger": str(directory / "external.jsonl")}
        )
        state = Engine(
            spec,
            directory / "journal.jsonl",
            clock=RealClock(),
            registry=registry,
            inputs=INPUTS,
            seed=7,
        ).execute()
        print(_rule(name, ink), file=out)
        print(status_block(state, spec, ink), file=out)
        probe = registry.meta["probe"]()
        entries = probe["keys"]
        calls = int(probe["calls"])
        absorbed = max(0, calls - len(entries))
        tail = f" · {absorbed} duplicate write absorbed" if absorbed else ""
        print("  " + ink.dim(f"external: {len(entries)} entries · {calls} calls{tail}"), file=out)
        report = verify(directory / "journal.jsonl", spec)
        verdict = ink.ok("verified") if report.ok else ink.bad("VERIFY FAILED")
        print("  " + verdict + " · " + report.summary(), file=out)
        ok = ok and state.status == expected and report.ok

    knocks = 0
    happened = 0
    for name in ("order", "order-bad"):
        spec = load_spec(root / "specs" / f"{name}.json")
        sweep_root = Path(tempfile.mkdtemp(dir=base, prefix=f"sweep-{name}-"))

        def make_env(directory: Path, spec: Any = spec) -> Tuple[Any, Any]:
            registry = build_registry(
                spec, {"store": str(directory), "ledger": str(directory / "external.jsonl")}
            )
            return registry, registry.meta["probe"]

        report = run_sweep(spec, sweep_root, make_env, inputs=INPUTS, seed=7)
        print(_rule(f"crash sweep · {name}", ink), file=out)
        print(sweep_block(report, ink), file=out)
        ok = ok and report.ok
        knocks += sum(point.calls for point in report.points) + report.baseline.calls
        happened += sum(point.keys for point in report.points) + report.baseline.keys

    print(
        "  "
        + ink.dim(
            f"{knocks} knocks on the door, {happened} things happened; "
            f"the difference is what a crash costs"
        ),
        file=out,
    )
    print("  " + ink.dim(f"journals under {base}"), file=out)
    return 0 if ok else 1
