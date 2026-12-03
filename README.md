# ballast

[![tests](https://github.com/18971181532/ballast/actions/workflows/tests.yml/badge.svg)](https://github.com/18971181532/ballast/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)
![License](https://img.shields.io/badge/license-MIT-blue)

**A durable execution engine that can be killed at any line of its own journal, and does not
knock twice.**

Every workflow that touches the world has a window: the card was charged, and the process died
before it could write down that it had. Everything after that window is a guess — retry and you
might charge twice, don't retry and you might never charge at all.

Most engines answer with a promise they cannot keep. `ballast` answers with a record. A step's
outcome is one line in an append-only journal, fsynced before the engine acts on it, and every
side effect goes through a key the engine hands you. A crash costs an attempt or a duplicate
*request*; it never costs a duplicate *effect*, because the key is the same on the retry and the
other side can see it twice.

The claim is not a code review. `ballast sweep` runs the workflow once cleanly, then again for
every single journal write it made, killing the process before that write and resuming — and
compares all of the endings:

```
$ ballast demo
── order ───────────────────────────────────────────────────────────
order · r-363a7fc5 · succeeded
  ✓ reserve  inventory.reserve  1 attempt   succeeded
  ✓ charge   payments.charge    3 attempts  succeeded
  ✓ pack     warehouse.pack     1 attempt   succeeded
  ✓ ship     shipping.dispatch  1 attempt   succeeded
  ✓ notify   mail.send          1 attempt   succeeded
  5 steps · 7 attempts · 4 effects · 0 compensations · 20 records · 1.31s
  external: 4 entries · 4 calls
  verified · journal ok · 20 records · 5 steps · 7 attempts · 4 effects · 0 compensations · succeeded

── crash sweep · order-bad ─────────────────────────────────────────
  crash  status       attempts  effects  ledger  verdict
  clean  compensated         6        4     4/4  ok
      1  compensated         6        4     4/4  ok
      ...
     22  compensated         6        4     5/4  ok
  22 crash points · 22/22 identical outcomes · 22/22 journals verified
  184 knocks on the door, 176 things happened; the difference is what a crash costs
```

Forty-two crash points across two workflows. Every one ends in the same state, every recovered
journal passes `ballast verify`, and the eight runs that had to knock twice left exactly one entry
each.

![ballast's shape: a spec and an activity registry feed the engine, the engine appends to a journal, the journal folds into state, and verify and sweep read the same lines](docs/architecture.svg)

---

## Contents

- [The window](#the-window)
- [What it does](#what-it-does)
- [Requirements](#requirements)
- [Install and run](#install-and-run)
- [Usage](#usage)
- [The spec](#the-spec)
- [The activity contract](#the-activity-contract)
- [What it will not do](#what-it-will-not-do)
- [How it decides](#how-it-decides)
- [Tests](#tests)
- [Layout](#layout)
- [License](#license)

---

## The window

Suppose a step charges a card. The engine writes `attempt_started`, calls the activity, the
activity charges, and then the process is killed before `step_succeeded` lands. On restart the
journal says the attempt began and never reported. What should happen?

Three answers are possible, and only one of them is honest.

*Assume it failed and charge again.* Now the customer may have paid twice, and no amount of
retrying fixes that.

*Assume it succeeded and skip it.* Now the customer may have paid nothing, and the run claims a
charge that never happened.

*Run it again, under the same identity.* The activity asks the payment gateway to charge with
`Idempotency-Key: charge:r-363a7fc5:A-1042`. The gateway has seen that key; it returns the original
charge instead of making a new one. The retry is free.

`ballast` takes the third answer, and it is the only place in this project where a crash changes
what the code does:

> a crash is not a failure, so it does not spend an attempt;
> a replayed attempt keeps its number, its seed and its keys.

An attempt that failed is a different thing: it gets a new number, a new random seed, and it spends
the retry budget the step was given.

## What it does

- **A journal is the only writer.** The engine never mutates its own state. It appends a record and
  folds it, so the state in memory and the state a fresh process would recover are the same object
  by construction. There is no second recovery path to rot.
- **Every record is fsynced before it is acted on.** A record is committed when its trailing
  newline is on disk; a torn tail is dropped and counted, and a hole in the middle rejects the file.
- **Effects are keyed.** `ctx.effect(key, fn)` hands the key to `fn`, returns the recorded value
  without calling `fn` at all when the key is already in the journal, and refuses to let two steps
  share a key.
- **The saga is ordered.** A run that gives up unwinds its successes in reverse completion order.
  A failed undo does not stop the others — stopping at the first failure leaves more residue than
  continuing — and the run ends as `compensation_failed` with the list of what is still standing.
- **`verify` is a second opinion.** It reads the journal and checks what the engine never looks at:
  the unwind order, the digest of the spec that wrote it, the last record, the clock. It does not
  re-run the engine, because a verifier built out of the engine has the engine's bugs.
- **`sweep` enumerates instead of sampling.** N journal writes means N crash points, not a random
  sample of them.

## Requirements

Python 3.10 or newer. Nothing else — no third-party packages, no services, no daemon.

The test suite and the demo use only the standard library, and CI runs them on Linux, macOS and
Windows across Python 3.10–3.13.

## Install and run

From a checkout, with nothing installed:

```console
$ python run_tests.py          # 222 tests
$ python -m ballast demo       # two orders, two crash sweeps
$ python run_demos.py          # the same, with assertions
```

Or install the command:

```console
$ pip install .
$ ballast version
ballast 1.0.0
```

The demo reads `specs/order.json` and `specs/order-bad.json` from the checkout, so run it from the
repository root.

## Usage

A run needs a spec, an activity module and somewhere to keep journals.

```console
$ ballast run specs/order.json \
    --input order=A-1042 --input sku=SKU-9 --input qty=2 \
    --input amount=499 --input address="Hangzhou, CN" --input email=ops@example.com
order · r-1f4c9a02 · succeeded
  ✓ reserve  inventory.reserve  1 attempt   succeeded
  ✓ charge   payments.charge    3 attempts  succeeded
  ✓ pack     warehouse.pack     1 attempt   succeeded
  ✓ ship     shipping.dispatch  1 attempt   succeeded
  ✓ notify   mail.send          1 attempt   succeeded
  5 steps · 7 attempts · 4 effects · 0 compensations · 20 records · 1.31s
  external: 4 entries · 4 calls
```

`charge` fails twice — the demo gateway times out and then returns 503 — and succeeds on the third
attempt, which is why the row says three.

Look at what it wrote:

```console
$ ballast log r-1f4c9a02
   #  t      record            detail
   1  0.000  run_started       order r-1f4c9a02 · spec de7d1d1ed622bde4
   2  0.001  attempt_started   reserve #1
   3  0.005  effect_committed  reserve:r-1f4c9a02:SKU-9 · by reserve
   4  0.005  step_succeeded    reserve #1
   5  0.006  attempt_started   charge #1
   6  0.006  attempt_failed    charge #1 · retry in 0.496276s · Transient: gateway timed out after 30s
   7  0.006  attempt_started   pack #1
   ...
```

`pack` runs between the first and second charge attempt, because it only needs `reserve` and the
retry is waiting. Declaration order is the tie-break, so the same spec schedules identically every
time.

Kill it on purpose, then finish it:

```console
$ ballast run specs/order.json --run-id r-killed --crash-at 12 \
    --input order=A-1042 --input sku=SKU-9 --input qty=2 \
    --input amount=499 --input address="Hangzhou, CN" --input email=ops@example.com
ballast: stopped before journal write #12; 11 record(s) are on disk
ballast: resume with `ballast resume r-killed`
$ echo $?
70

$ ballast resume r-killed
order · r-killed · succeeded
  ...
  external: 4 entries · 5 calls · 1 duplicate write absorbed

$ ballast verify r-killed --spec specs/order.json
ok · journal ok · 21 records · 5 steps · 7 attempts · 4 effects · 0 compensations · succeeded
  · 1 attempt(s) were replayed where the process had died
```

Five calls, four effects. The fifth call is the one the crash interrupted: the charge reached the
ledger, the record did not, and the replay knocked again with the same key. That is the window, and
`ballast` says so instead of hiding it.

The other commands:

| command | what it answers |
| --- | --- |
| `ballast status RUN` | the tree, the counters, the reason it ended |
| `ballast log RUN [--json]` | every record, in the order it was committed |
| `ballast verify RUN [--spec FILE]` | is this journal internally consistent, and did `FILE` write it? |
| `ballast crash SPEC --at N` | die at write N, then finish the run |
| `ballast sweep SPEC` | die at *every* write, and compare the endings |
| `ballast runs` | what is in this store |
| `ballast demo` | both example orders and both sweeps |

Exit codes: `0` the run succeeded, `1` it ended badly, `2` the spec or the command line is wrong,
`3` the journal is wrong, `70` the run was stopped at a named write.

## The spec

```json
{
  "name": "order",
  "version": 1,
  "activities": "../examples/order_activities.py",
  "steps": [
    {
      "id": "reserve",
      "activity": "inventory.reserve",
      "args": { "sku": "$input.sku", "qty": "$input.qty" },
      "retry": { "max": 2, "backoff": 0.05 },
      "compensate": "inventory.release"
    }
  ]
}
```

| field | meaning |
| --- | --- |
| `id` | unique, and the name the journal uses |
| `activity` | a name the activity module registered |
| `args` | values; `$input.<name>` is replaced from the run's inputs |
| `needs` | step ids that must succeed first; the graph must be acyclic |
| `retry.max` | total attempts, not retries; `1` means no retry |
| `retry.backoff` | seconds before attempt 2, doubled each time |
| `retry.cap` | the ceiling on that doubling |
| `retry.jitter` | `[0, 1)`; deterministic, derived from the run's seed and the attempt |
| `compensate` | an activity to undo this step, receiving the step's result |
| `optional` | a failure here does not end the run |

Unknown keys are rejected. A misspelled `compensate` does not produce an error at three in the
morning; it produces a run that claims to have unwound and did not.

The digest covers the normalised spec — defaults filled in, keys sorted — so a resume can tell "the
same workflow" from "a workflow that happens to share a name". A run carries its own copy of the
spec, and `verify --spec` is how you check the file on disk still agrees with it.

## The activity contract

An activity is a function that takes a context and the step's arguments:

```python
def charge(ctx, order, amount):
    if ctx.attempt == 1:
        raise Transient("gateway timed out after 30s")
    entry = ctx.effect(
        f"charge:{ctx.run}:{order}",
        lambda key: ledger.commit(key, "charge", {"order": order, "amount": amount}),
    )
    return entry["payload"]
```

| on the context | what it gives you |
| --- | --- |
| `ctx.effect(key, fn)` | the only way out; `fn` receives the key and is called once per key |
| `ctx.run` / `ctx.step` / `ctx.attempt` | identity, stable across a replay |
| `ctx.input` | the values the run was started with |
| `ctx.now()` | the engine's clock |
| `ctx.random()` | a generator seeded by `(run, step, attempt)` |

Raise `ballast.Fatal` for a failure that another attempt will not fix. Anything else is treated as
transient until the retry budget runs out.

`ctx.effect` is the whole contract, and it is worth being precise about what it does and does not
give you. It guarantees that the key is identical on every retry and every replay, that a recorded
key is never spent twice, and that the recorded value is returned without calling `fn` when the key
is already there. It cannot make your database and this journal commit together. If the process
dies inside `fn` — after the gateway charged, before the record landed — `fn` runs again. That is
exactly why it receives the key.

## What it will not do

- **Make two systems atomic.** Nothing can, without a distributed transaction. `ballast` gives you
  a stable key and a record of what it knows; the other side has to honour the key.
- **Stop a duplicate call.** It stops a duplicate *effect*. Runs that die at the wrong moment knock
  twice — the sweep counts them, and the demo prints `5/4` for exactly those points.
- **Retry an undo.** A compensation gets one attempt. A run that cannot fully unwind ends as
  `compensation_failed` and names the residue.
- **Interrupt a running activity.** There are no timeouts, because a Python thread cannot be killed
  safely and a timeout that only sometimes fires is worse than none.
- **Run steps in parallel.** The scheduler is a single loop; declaration order is the only
  tie-break. Determinism is worth more here than throughput.
- **Migrate a journal to a new spec.** A changed spec cannot resume an old run; start a new one.

## How it decides

**The journal is the only writer.** `_emit` appends and folds. The fold is the only code that
assigns state, so a live run and a recovered run go through the same transitions. If a transition
is illegal — a success without an attempt, an effect on a step that is not running, a record after
the end — the fold names the record and refuses.

**A replayed attempt keeps its number.** `attempt_started` with the number already in use is legal
only when that attempt never reported; anything else is a bug. This is what keeps a crash from
spending the retry budget, and what makes `ctx.random()` reproduce the same choices on the replay.

**The unwind is ordered.** Compensations run newest-first over the steps that actually succeeded.
`verify` recomputes that order from the journal and fails the journal if the two disagree, because
a saga that unwinds out of order produces the wrong residue even when every individual undo works.

**The crash is not in the engine.** `Fault(at=N)` raises `CrashInjected` — a `BaseException`, so no
`except Exception` in an activity, a retry helper or a user's code can swallow it — immediately
before the Nth append. That is the only crash mechanism in the project. Every crash the sweep
claims to survive is a crash it can name.

**The sweep compares outcomes, not costs.** Terminal status, committed effects, compensation order
and the external ledger must match the clean run. Attempts are allowed to differ; in the demo they
do not, which is a stronger result than the one claimed.

## Tests

```
$ python run_tests.py
222 tests, 2,235 lines of test code
```

The suite is `unittest`, no plugins. It is grouped by the question each file answers:

| file | what it pins down |
| --- | --- |
| `test_journal.py` | the newline rule, torn tails, holes in the numbering, fsync, faults |
| `test_spec.py` | every rejection, the digest's stability, argument templates |
| `test_state.py` | every legal transition, and a refusal for every illegal one |
| `test_engine.py` | scheduling, retries, fatal failures, effects, replays, the saga |
| `test_verify.py` | journals the engine would never write, and the checks that catch them |
| `test_chaos.py` | the sweep itself: every point, every verification, the 2/1 ledger row |
| `test_render.py` | the tree, the timeline, the sweep table |
| `test_cli.py` | exit codes, `--json`, crash and resume, a store that already has the run |
| `test_demo.py` | the demo's numbers, parsed out of its own output |

CI runs the suite, then `run_demos.py`, then a crash-and-resume through the installed command, on
three operating systems and four Python versions.

## Layout

```
ballast/
├── ballast/
│   ├── journal.py      append-only, fsynced, torn tails dropped, holes refused
│   ├── state.py        the fold: records in, RunState out, illegal transitions refused
│   ├── engine.py       the loop: decide, attempt, unwind, emit
│   ├── spec.py         parse, validate, digest, resolve $input
│   ├── activities.py   the registry and the Context that owns ctx.effect
│   ├── verify.py       the second opinion, which never re-runs the engine
│   ├── chaos.py        Fault, the sweep, and the signature it compares
│   ├── render.py       the tree, the timeline, the sweep table
│   ├── cli.py          run / resume / status / log / verify / crash / sweep / runs / demo
│   ├── demo.py         two orders and two sweeps
│   ├── clock.py        real time, and a clock that only moves when asked
│   ├── ink.py          colour, when someone is watching
│   └── errors.py       every failure with a place
├── examples/order_activities.py    a ledger that de-duplicates by key
├── specs/order.json                the order that succeeds
├── specs/order-bad.json            the order the carrier refuses
├── tests/                          222 tests
├── docs/architecture.svg
├── run_tests.py
├── run_demos.py
└── pyproject.toml
```

15 modules, 3,009 lines; the largest is the CLI at 537.

## License

MIT. See [LICENSE](LICENSE).
