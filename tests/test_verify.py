"""Verify reads the journal, not the engine — so its tests feed it journals."""

from __future__ import annotations

import json
import unittest
from typing import Any, Dict, List

from support import Case, Rig, always, write_journal

from ballast.spec import parse
from ballast.verify import verify

DIGESTLESS = "0" * 16


def rows(digest: str = DIGESTLESS) -> List[Any]:
    return [
        ("run_started", 0.0, {"run": "r-1", "workflow": "w", "digest": digest, "input": {}, "seed": 0}),
        ("attempt_started", 0.0, {"step": "a", "attempt": 1}),
        ("step_succeeded", 0.0, {"step": "a", "attempt": 1, "result": {"id": "res"}}),
        ("attempt_started", 0.0, {"step": "b", "attempt": 1}),
        ("step_succeeded", 0.0, {"step": "b", "attempt": 1, "result": {"id": "txn"}}),
        ("attempt_started", 0.0, {"step": "c", "attempt": 1}),
        ("attempt_failed", 0.0, {"step": "c", "attempt": 1, "error": "Fatal: no", "kind": "fatal"}),
        ("compensation_started", 0.0, {"step": "b"}),
        ("compensation_succeeded", 0.0, {"step": "b", "result": None}),
        ("compensation_started", 0.0, {"step": "a"}),
        ("compensation_succeeded", 0.0, {"step": "a", "result": None}),
        ("run_finished", 0.0, {"status": "compensated", "detail": "step c failed"}),
    ]


def rows_unwound_the_wrong_way(digest: str) -> List[Any]:
    made = rows(digest)
    made[7:] = [
        ("compensation_started", 0.0, {"step": "a"}),
        ("compensation_succeeded", 0.0, {"step": "a", "result": None}),
        ("compensation_started", 0.0, {"step": "b"}),
        ("compensation_succeeded", 0.0, {"step": "b", "result": None}),
        ("run_finished", 0.0, {"status": "compensated", "detail": "step c failed"}),
    ]
    return made


SPEC = parse(
    {
        "name": "w",
        "steps": [
            {"id": "a", "activity": "x", "compensate": "undo"},
            {"id": "b", "activity": "x", "compensate": "undo"},
            {"id": "c", "activity": "x", "needs": ["a", "b"]},
        ],
    }
)


class Good(Case):
    def test_a_well_formed_run_passes(self) -> None:
        write_journal(self.path(), rows(SPEC.digest()))
        report = verify(self.path(), SPEC)
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(report.stats["status"], "compensated")
        self.assertEqual(report.stats["records"], 12)
        self.assertEqual(report.stats["compensations"], 2)

    def test_the_summary_says_what_was_checked(self) -> None:
        write_journal(self.path(), rows(SPEC.digest()))
        summary = verify(self.path(), SPEC).summary()
        self.assertIn("journal ok", summary)
        self.assertIn("12 records", summary)
        self.assertIn("3 steps", summary)

    def test_a_real_run_passes(self) -> None:
        def boom(ctx: Any, **kwargs: Any) -> Any:
            raise RuntimeError("no")

        steps = [
            {"id": "a", "activity": "a", "compensate": "undo"},
            {"id": "b", "activity": "b", "needs": ["a"]},
        ]
        rig = Rig(self, steps, {"a": always(1), "b": boom, "undo": always("undone")})
        rig.run()
        report = verify(rig.path, rig.spec)
        self.assertTrue(report.ok, report.problems)

    def test_a_replayed_attempt_is_noted_but_not_a_problem(self) -> None:
        made = rows(SPEC.digest())
        made.insert(2, ("attempt_started", 0.0, {"step": "a", "attempt": 1}))
        write_journal(self.path(), made)
        report = verify(self.path(), SPEC)
        self.assertTrue(report.ok, report.problems)
        self.assertTrue(any("replayed" in note for note in report.notes))

    def test_a_torn_tail_is_noted(self) -> None:
        write_journal(self.path(), rows(SPEC.digest()))
        with self.path().open("ab") as handle:
            handle.write(b'{"seq":13,"type":"run_fi')
        report = verify(self.path(), SPEC)
        self.assertTrue(report.ok, report.problems)
        self.assertTrue(any("torn" in note for note in report.notes))


class Bad(Case):
    def assert_problem(self, made, needle: str, spec=SPEC) -> None:
        write_journal(self.path(), made)
        report = verify(self.path(), spec)
        self.assertFalse(report.ok)
        joined = " | ".join(report.problems)
        self.assertIn(needle, joined)

    def test_an_empty_journal(self) -> None:
        report = verify(self.path(), SPEC)
        self.assertFalse(report.ok)
        self.assertIn("empty", report.problems[0])

    def test_a_corrupt_line(self) -> None:
        self.path().write_text("{nope\n", encoding="utf-8")
        report = verify(self.path(), SPEC)
        self.assertFalse(report.ok)

    def test_a_different_spec(self) -> None:
        made = rows("a" * 16)
        self.assert_problem(made, "but")

    def test_an_unknown_step(self) -> None:
        made = rows(SPEC.digest())
        made.insert(-1, ("attempt_started", 0.0, {"step": "ghost", "attempt": 1}))
        made.insert(-1, ("attempt_failed", 0.0, {"step": "ghost", "attempt": 1, "error": "x", "kind": "fatal"}))
        self.assert_problem(made, "ghost")

    def test_compensations_out_of_order(self) -> None:
        self.assert_problem(rows_unwound_the_wrong_way(SPEC.digest()), "reverse order")

    def test_a_failed_run_that_compensated_anyway(self) -> None:
        made = rows(SPEC.digest())
        made[-1] = ("run_finished", 0.0, {"status": "failed", "detail": "x"})
        self.assert_problem(made, "compensations")

    def test_a_success_that_left_a_required_step_behind(self) -> None:
        made = rows(SPEC.digest())
        made[-1] = ("run_finished", 0.0, {"status": "succeeded", "detail": ""})
        self.assert_problem(made, "required step")

    def test_a_record_after_the_end(self) -> None:
        made = rows(SPEC.digest())
        made.append(("attempt_started", 0.0, {"step": "a", "attempt": 2}))
        self.assert_problem(made, "after the run already ended")

    def test_a_journal_that_never_finished(self) -> None:
        made = rows(SPEC.digest())[:-1]
        self.assert_problem(made, "never finished")

    def test_a_duplicate_success(self) -> None:
        made = rows(SPEC.digest())
        made.insert(3, ("step_succeeded", 0.0, {"step": "a", "attempt": 1, "result": None}))
        self.assert_problem(made, "without a live attempt")

    def test_time_going_backwards(self) -> None:
        made = rows(SPEC.digest())
        made[5] = ("attempt_started", -1.0, {"step": "c", "attempt": 1})
        self.assert_problem(made, "back in time")

    def test_every_problem_is_listed_not_just_the_first(self) -> None:
        write_journal(self.path(), rows_unwound_the_wrong_way("b" * 16))
        report = verify(self.path(), SPEC)
        self.assertGreaterEqual(len(report.problems), 2)


if __name__ == "__main__":
    unittest.main()
