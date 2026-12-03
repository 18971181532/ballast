#!/usr/bin/env python3
"""Run the demo the way a stranger would, from a checkout, and check the claims.

This is the CI counterpart to the README: every number the README quotes is
either printed here or asserted here.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PYTHON = sys.executable


def run(*args: str, expect: int = 0) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["NO_COLOR"] = "1"
    proc = subprocess.run(
        [PYTHON, "-m", "ballast", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    if proc.returncode != expect:
        print(proc.stdout)
        print(proc.stderr, file=sys.stderr)
        raise SystemExit(f"expected exit {expect}, got {proc.returncode}: {' '.join(args)}")
    return proc


def main() -> int:
    store = Path(tempfile.mkdtemp(prefix="ballast-run-demos-"))
    checks = []

    demo = run("--store", str(store), "--color", "never", "demo")
    assert "MISMATCH" not in demo.stdout
    assert "differs" not in demo.stdout
    points = re.findall(r"(\d+) crash points · (\d+)/(\d+) identical outcomes · (\d+)/(\d+) journals verified", demo.stdout)
    assert len(points) == 2, demo.stdout
    for total, same, all_, verified, all2 in points:
        assert total == same == all_ == verified == all2, demo.stdout
    knocks = re.search(r"(\d+) knocks on the door, (\d+) things happened", demo.stdout)
    assert knocks and int(knocks.group(1)) > int(knocks.group(2))
    checks.append(("the demo", f"{points[0][0]}+{points[1][0]} crash points, {knocks.group(1)} knocks → {knocks.group(2)} effects"))

    args = [
        "--input", "order=A-7", "--input", "sku=SKU-2", "--input", "qty=1",
        "--input", "amount=42", "--input", "address=Hangzhou", "--input", "email=a@b",
    ]
    crashed = run("--store", str(store), "run", "specs/order.json", "--run-id", "r-demo", "--crash-at", "12", *args, expect=70)
    assert "stopped before journal write #12" in crashed.stderr
    run_id = re.search(r"resume with `ballast resume (\S+)`", crashed.stderr).group(1)
    resumed = run("--store", str(store), "--color", "never", "resume", run_id)
    assert "succeeded" in resumed.stdout
    checks.append(("a run that dies at write 12", "resumed, " + re.search(r"(\d+) records", resumed.stdout).group(0)))

    verified = run("--store", str(store), "--color", "never", "verify", run_id, "--spec", "specs/order.json")
    assert "journal ok" in verified.stdout
    assert "replayed" in verified.stdout
    checks.append(("verify", verified.stdout.strip().splitlines()[0][:60]))

    swept = run("--store", str(store), "--color", "never", "sweep", "specs/order.json", *args)
    assert "differs" not in swept.stdout
    total = re.search(r"(\d+) crash points · (\d+)/(\d+) identical outcomes", swept.stdout)
    assert total and total.group(1) == total.group(2) == total.group(3)
    checks.append(("sweep specs/order.json", f"{total.group(2)}/{total.group(3)} identical"))

    print()
    for index, (name, detail) in enumerate(checks, start=1):
        print(f"  {index}. {name:<28} ok   {detail}")
    print(f"\n  store: {store}")
    print("  everything the README claims, checked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
