"""Rendering: the journal, made legible."""

from __future__ import annotations

import unittest

from support import Case, Rig, always

from ballast.chaos import Point, SweepReport
from ballast.ink import Ink
from ballast.journal import load
from ballast.render import runs_block, status_block, sweep_block, timeline

INK = Ink(False)


def completed(case: Case, attempts: int = 1):
    steps = [{"id": "a", "activity": "work"}, {"id": "b", "activity": "work", "needs": ["a"]}]
    rig = Rig(case, steps, {"work": always(1)})
    state = rig.run()
    return rig, state


class Status(Case):
    def test_the_header_names_the_run_and_the_outcome(self) -> None:
        rig, state = completed(self)
        text = status_block(state, rig.spec, INK)
        self.assertIn("test · r-rig · succeeded", text)

    def test_every_step_is_one_line(self) -> None:
        rig, state = completed(self)
        text = status_block(state, rig.spec, INK)
        self.assertIn("✓ a", text)
        self.assertIn("✓ b", text)
        self.assertEqual(len([line for line in text.splitlines() if "work" in line]), 2)

    def test_attempt_counts_are_pluralised(self) -> None:
        rig = Rig(
            self,
            [{"id": "a", "activity": "a", "retry": {"max": 3}}],
            {"a": lambda ctx, **k: (_ for _ in ()).throw(RuntimeError("x")) if ctx.attempt < 3 else "ok"},
        )
        state = rig.run()
        text = status_block(state, rig.spec, INK)
        self.assertIn("3 attempts", text)

    def test_a_single_attempt_is_not_plural(self) -> None:
        rig, state = completed(self)
        self.assertIn("1 attempt ", status_block(state, rig.spec, INK))

    def test_a_step_that_never_ran_says_so(self) -> None:
        steps = [{"id": "a", "activity": "a"}, {"id": "b", "activity": "b", "needs": ["a"]}]

        def boom(ctx, **kwargs):
            raise RuntimeError("no")

        rig = Rig(self, steps, {"a": boom, "b": always(2)})
        state = rig.run()
        text = status_block(state, rig.spec, INK)
        self.assertIn("not reached", text)

    def test_the_counters_are_there(self) -> None:
        rig, state = completed(self)
        text = status_block(state, rig.spec, INK)
        self.assertIn("2 steps", text)
        self.assertIn("2 attempts", text)
        self.assertIn("6 records", text)

    def test_the_failure_detail_is_shown(self) -> None:
        def boom(ctx, **kwargs):
            raise RuntimeError("the card was declined")

        rig = Rig(self, [{"id": "a", "activity": "a"}], {"a": boom})
        state = rig.run()
        self.assertIn("the card was declined", status_block(state, rig.spec, INK))

    def test_an_empty_state_says_so(self) -> None:
        from ballast.state import RunState

        self.assertIn("no records", status_block(RunState(), None, INK))

    def test_colour_adds_escapes_and_no_colour_does_not(self) -> None:
        rig, state = completed(self)
        plain = status_block(state, rig.spec, Ink(False))
        painted = status_block(state, rig.spec, Ink(True))
        self.assertNotIn("\x1b[", plain)
        self.assertIn("\x1b[", painted)


class Timeline(Case):
    def test_every_record_is_a_line(self) -> None:
        rig, _ = completed(self)
        text = timeline(load(rig.path).records, INK)
        self.assertIn("run_started", text)
        self.assertIn("attempt_started", text)
        self.assertIn("step_succeeded", text)
        self.assertIn("run_finished", text)

    def test_the_sequence_is_numbered(self) -> None:
        rig, _ = completed(self)
        text = timeline(load(rig.path).records, INK)
        self.assertIn(" 1  ", text)
        self.assertIn(" 6  ", text)

    def test_an_effect_shows_its_key(self) -> None:
        def pay(ctx, **kwargs):
            return ctx.effect("charge:A-1", lambda key: {"id": "txn"})

        rig = Rig(self, [{"id": "a", "activity": "pay"}], {"pay": pay})
        rig.run()
        text = timeline(load(rig.path).records, INK)
        self.assertIn("charge:A-1", text)

    def test_a_retry_shows_its_delay(self) -> None:
        rig = Rig(
            self,
            [{"id": "a", "activity": "a", "retry": {"max": 2, "backoff": 2.0}}],
            {"a": lambda ctx, **k: "ok" if ctx.attempt > 1 else (_ for _ in ()).throw(RuntimeError("x"))},
        )
        rig.run()
        text = timeline(load(rig.path).records, INK)
        self.assertIn("retry in 2s", text)

    def test_an_empty_journal_says_so(self) -> None:
        self.assertIn("no records", timeline([], INK))


class Sweep(Case):
    def report(self) -> SweepReport:
        clean = Point(at=None, status="succeeded", attempts=2, effects=1, compensations=0, calls=1, keys=1, matches=True, verified=True)
        points = [
            Point(at=1, status="succeeded", attempts=2, effects=1, compensations=0, calls=1, keys=1, matches=True, verified=True),
            Point(at=2, status="succeeded", attempts=2, effects=1, compensations=0, calls=2, keys=1, matches=True, verified=True),
            Point(at=3, status="failed", attempts=2, effects=1, compensations=0, calls=1, keys=1, matches=False, verified=True),
        ]
        return SweepReport(baseline=clean, points=points, writes=3)

    def test_the_table_has_a_row_per_point_and_a_clean_row(self) -> None:
        text = sweep_block(self.report(), INK)
        self.assertIn("clean", text)
        self.assertIn("crash", text)
        for number in ("1", "2", "3"):
            self.assertIn(f" {number}  ", text)

    def test_a_mismatch_is_visible(self) -> None:
        text = sweep_block(self.report(), INK)
        self.assertIn("differs", text)

    def test_the_ledger_column_shows_calls_over_keys(self) -> None:
        text = sweep_block(self.report(), INK)
        self.assertIn("2/1", text)

    def test_an_empty_sweep_says_so(self) -> None:
        self.assertIn("no crash points", sweep_block(SweepReport(), INK))


class Runs(Case):
    def test_an_empty_store_suggests_a_command(self) -> None:
        self.assertIn("ballast run", runs_block([], INK))

    def test_a_run_is_listed(self) -> None:
        rows = [{"run": "r-1", "workflow": "order", "status": "succeeded", "steps": 3, "records": 9}]
        text = runs_block(rows, INK)
        self.assertIn("r-1", text)
        self.assertIn("order", text)
        self.assertIn("9 records", text)


if __name__ == "__main__":
    unittest.main()
