"""The outside world, for the demo.

Three services and one rule: every write is keyed, and the key is the one the
engine handed us.  The ledger keeps a line per key and ignores a second write
with a key it has already seen — which is exactly what a payment gateway with
an ``Idempotency-Key`` header does, and exactly why the engine can promise
"once" without pretending it can commit two systems atomically.

``calls`` counts every knock on the door, de-duplicated or not.  ``entries``
counts what actually happened.  The gap between the two is the honest measure
of what a crash costs.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from ballast import Fatal
from ballast.activities import Registry


class Transient(Exception):
    """Worth another attempt."""


def _ident(prefix: str, key: str) -> str:
    return prefix + hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]


class Ledger:
    """An append-only external system that de-duplicates by key.

    Two files, because "how many times were we asked" and "how many things
    happened" are different questions and a crash makes them differ.  The
    request log is written first and unconditionally; the effect log only gets
    a line for a key it has not seen.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.requests = self.path.with_name(self.path.stem + ".requests" + self.path.suffix)

    def _lines(self, path: Path) -> List[Dict[str, Any]]:
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def entries(self) -> List[Dict[str, Any]]:
        return self._lines(self.path)

    @property
    def calls(self) -> int:
        return len(self._lines(self.requests))

    def commit(self, key: str, kind: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.requests.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"key": key}, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        for entry in self.entries():
            if entry["key"] == key:
                return entry
        entry = {"key": key, "kind": kind, "payload": payload}
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return entry


def build(ledger: Ledger, registry: Optional[Registry] = None) -> Registry:
    if registry is None:
        registry = Registry()

    @registry.activity("inventory.reserve", summary="hold stock for an order")
    def reserve(ctx: Any, sku: str, qty: int) -> Dict[str, Any]:
        key = f"reserve:{ctx.run}:{sku}"
        entry = ctx.effect(
            key, lambda k: ledger.commit(k, "reserve", {"id": _ident("res-", k), "sku": sku, "qty": int(qty)})
        )
        return dict(entry["payload"])

    @registry.activity("payments.charge", summary="take the money")
    def charge(ctx: Any, order: str, amount: float) -> Dict[str, Any]:
        # A gateway that times out twice and then works.  It keys the failure on
        # the attempt number, not on a counter, so a replayed attempt behaves
        # exactly like the attempt it replaces.
        if ctx.attempt == 1:
            raise Transient("gateway timed out after 30s")
        if ctx.attempt == 2:
            raise Transient("gateway replied 503")
        key = f"charge:{ctx.run}:{order}"
        entry = ctx.effect(
            key,
            lambda k: ledger.commit(
                k, "charge", {"id": _ident("txn-", k), "order": order, "amount": round(float(amount), 2)}
            ),
        )
        return dict(entry["payload"])

    @registry.activity("warehouse.pack", summary="put it in a box (no side effect)")
    def pack(ctx: Any, sku: str) -> Dict[str, Any]:
        carton = "ctn-" + hashlib.sha256(f"{ctx.run}:{sku}".encode("utf-8")).hexdigest()[:6]
        return {"carton": carton, "sku": sku}

    @registry.activity("shipping.dispatch", summary="hand it to the carrier")
    def dispatch(ctx: Any, order: str, address: str) -> Dict[str, Any]:
        key = f"ship:{ctx.run}:{order}"
        entry = ctx.effect(
            key,
            lambda k: ledger.commit(k, "ship", {"id": _ident("shp-", k), "order": order, "address": address}),
        )
        return dict(entry["payload"])

    @registry.activity("shipping.refuse", summary="a carrier that will not take it")
    def refuse(ctx: Any, order: str, address: str) -> Dict[str, Any]:
        raise Fatal(f"carrier does not serve {address!r}")

    @registry.activity("mail.send", summary="tell the customer")
    def send(ctx: Any, to: str) -> Dict[str, Any]:
        key = f"mail:{ctx.run}:{to}"
        entry = ctx.effect(
            key, lambda k: ledger.commit(k, "mail", {"id": _ident("msg-", k), "to": to})
        )
        return dict(entry["payload"])

    @registry.activity("inventory.release", summary="give the stock back")
    def release(ctx: Any, reservation: Dict[str, Any]) -> Dict[str, Any]:
        key = f"release:{ctx.run}:{reservation['id']}"
        entry = ctx.effect(
            key,
            lambda k: ledger.commit(k, "release", {"reservation": reservation["id"]}),
        )
        return dict(entry["payload"])

    @registry.activity("payments.refund", summary="give the money back")
    def refund(ctx: Any, charge: Dict[str, Any]) -> Dict[str, Any]:
        key = f"refund:{ctx.run}:{charge['id']}"
        entry = ctx.effect(
            key, lambda k: ledger.commit(k, "refund", {"charge": charge["id"], "amount": charge["amount"]})
        )
        return dict(entry["payload"])

    @registry.activity("shipping.cancel", summary="take it back from the carrier")
    def cancel(ctx: Any, shipment: Dict[str, Any]) -> Dict[str, Any]:
        key = f"cancel:{ctx.run}:{shipment['id']}"
        entry = ctx.effect(
            key, lambda k: ledger.commit(k, "cancel", {"shipment": shipment["id"]})
        )
        return dict(entry["payload"])

    registry.meta["ledger"] = ledger
    registry.meta["probe"] = lambda: {
        "keys": sorted(entry["key"] for entry in ledger.entries()),
        "calls": ledger.calls,
    }
    return registry


def register(registry: Registry, options: Dict[str, Any]) -> None:
    """The entry point a spec's ``activities`` path must provide."""

    ledger = Ledger(Path(options.get("ledger") or "ledger.jsonl"))
    build(ledger, registry)
