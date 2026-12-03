"""The fold: every legal state, and a refusal for every illegal one."""

from __future__ import annotations

import unittest

from ballast.errors import JournalError
from ballast.journal import Record
from ballast.state import (
    COMPENSATED,
    COMPENSATION_FAILED,
    FAILED,
    NEW,
    PENDING,
    RUNNING,
    SKIPPED,
    SUCCEEDED,
    fold,
)


def rec(seq: int, record_type: str, t: float = 0.0, **data) -> Record:
    return Record(seq=seq, type=record_type, t=t, data=data)


def started(**extra) -> Record:
    fields = {"run": "r-1", "workflow": "w", "digest": "d1", "input": {"k": 1}, "seed": 7}
    fields.update(extra)
    return rec(1, "run_started", **fields)


def begin(seq: int = 2, step: str = "a", attempt: int = 1, t: float = 0.0) -> Record:
    return rec(seq, "attempt_started", t, step=step, attempt=attempt)


class Beginnings(unittest.TestCase):
    def test_an_empty_fold_is_new(self) -> None:
        state = fold([])
        self.assertEqual(state.status, NEW)
        self.assertEqual(state.records, 0)

    def test_run_started_sets_the_header(self) -> None:
        state = fold([started()])
        self.assertEqual(state.run, "r-1")
        self.assertEqual(state.workflow, "w")
        self.assertEqual(state.digest, "d1")
        self.assertEqual(state.input, {"k": 1})
        self.assertEqual(state.seed, 7)
        self.assertEqual(state.status, RUNNING)
        self.assertEqual(state.records, 1)

    def test_a_second_run_started_is_refused(self) -> None:
        with self.assertRaises(JournalError):
            fold([started(), started()])

    def test_a_record_before_run_started_is_refused(self) -> None:
        with self.assertRaises(JournalError) as caught:
            fold([begin()])
        self.assertIn("first record", str(caught.exception))


class Attempts(unittest.TestCase):
    def setUp(self) -> None:
        self.base = [started()]

    def test_an_attempt_creates_its_step(self) -> None:
        state = fold(self.base + [begin()])
        self.assertEqual(state.status_of("a"), RUNNING)
        self.assertEqual(state.steps["a"].attempts, 1)

    def test_an_attempt_must_be_one_more_than_the_last(self) -> None:
        with self.assertRaises(JournalError) as caught:
            fold(
                self.base
                + [
                    begin(),
                    rec(3, "attempt_failed", 0.0, step="a", attempt=1, error="x", kind="retry", delay=0.0),
                    begin(4, attempt=4),
                ]
            )
        self.assertIn("expected attempt 2", str(caught.exception))

    def test_a_retry_must_be_scheduled_before_the_next_attempt(self) -> None:
        with self.assertRaises(JournalError):
            fold(self.base + [begin(), begin(3, attempt=2)])

    def test_a_retry_sets_the_wake_up_time(self) -> None:
        state = fold(
            self.base
            + [begin(t=1.0), rec(3, "attempt_failed", 1.0, step="a", attempt=1, error="x", kind="retry", delay=2.5)]
        )
        self.assertEqual(state.status_of("a"), RUNNING)
        self.assertAlmostEqual(state.steps["a"].retry_at or 0, 3.5)

    def test_a_fatal_failure_ends_the_step(self) -> None:
        state = fold(
            self.base
            + [begin(), rec(3, "attempt_failed", 0.0, step="a", attempt=1, error="x", kind="fatal")]
        )
        self.assertEqual(state.status_of("a"), FAILED)

    def test_a_failure_needs_a_live_attempt(self) -> None:
        with self.assertRaises(JournalError):
            fold(self.base + [rec(2, "attempt_failed", 0.0, step="a", attempt=1, error="x", kind="fatal")])

    def test_a_failure_must_name_a_known_kind(self) -> None:
        with self.assertRaises(JournalError):
            fold(self.base + [begin(), rec(3, "attempt_failed", 0.0, step="a", attempt=1, error="x", kind="maybe")])

    def test_a_negative_retry_delay_is_refused(self) -> None:
        with self.assertRaises(JournalError):
            fold(
                self.base
                + [begin(), rec(3, "attempt_failed", 0.0, step="a", attempt=1, error="x", kind="retry", delay=-1)]
            )

    def test_a_success_records_the_result_and_the_order(self) -> None:
        state = fold(self.base + [begin(), rec(3, "step_succeeded", 0.0, step="a", attempt=1, result={"v": 2})])
        self.assertEqual(state.status_of("a"), SUCCEEDED)
        self.assertEqual(state.steps["a"].result, {"v": 2})
        self.assertEqual(state.order, ["a"])

    def test_a_success_without_an_attempt_is_refused(self) -> None:
        with self.assertRaises(JournalError):
            fold(self.base + [rec(2, "step_succeeded", 0.0, step="a", attempt=1, result=None)])

    def test_a_success_for_the_wrong_attempt_is_refused(self) -> None:
        with self.assertRaises(JournalError):
            fold(self.base + [begin(), rec(3, "step_succeeded", 0.0, step="a", attempt=2, result=None)])

    def test_an_attempt_after_a_success_is_refused(self) -> None:
        with self.assertRaises(JournalError):
            fold(
                self.base
                + [begin(), rec(3, "step_succeeded", 0.0, step="a", attempt=1, result=None), begin(4, attempt=2)]
            )

    def test_a_step_can_be_skipped_while_pending(self) -> None:
        state = fold(self.base + [rec(2, "step_skipped", 0.0, step="a", reason="needs b")])
        self.assertEqual(state.status_of("a"), SKIPPED)
        self.assertEqual(state.steps["a"].error, "needs b")

    def test_a_running_step_cannot_be_skipped(self) -> None:
        with self.assertRaises(JournalError):
            fold(self.base + [begin(), rec(3, "step_skipped", 0.0, step="a", reason="no")])

    def test_an_attempt_of_zero_is_refused(self) -> None:
        with self.assertRaises(JournalError):
            fold(self.base + [begin(attempt=0)])

    def test_a_replayed_attempt_is_accepted(self) -> None:
        # One attempt, two starts, one outcome: the process died in between.
        state = fold(self.base + [begin(), begin(3), rec(4, "step_succeeded", 0.0, step="a", attempt=1, result=1)])
        self.assertEqual(state.steps["a"].attempts, 1)
        self.assertEqual(state.status_of("a"), SUCCEEDED)


class Effects(unittest.TestCase):
    def setUp(self) -> None:
        self.base = [started(), begin()]

    def test_an_effect_is_recorded_once(self) -> None:
        state = fold(self.base + [rec(3, "effect_committed", 0.0, key="k", step="a", value={"id": 1})])
        self.assertEqual(state.effects, {"k": {"id": 1}})
        self.assertEqual(state.effect_owner, {"k": "a"})

    def test_a_key_cannot_be_spent_twice(self) -> None:
        with self.assertRaises(JournalError) as caught:
            fold(
                self.base
                + [
                    rec(3, "effect_committed", 0.0, key="k", step="a", value=1),
                    rec(4, "effect_committed", 0.0, key="k", step="a", value=2),
                ]
            )
        self.assertIn("already committed", str(caught.exception))

    def test_an_effect_needs_a_key(self) -> None:
        with self.assertRaises(JournalError):
            fold(self.base + [rec(3, "effect_committed", 0.0, key="", step="a", value=1)])

    def test_an_effect_must_belong_to_a_live_step(self) -> None:
        with self.assertRaises(JournalError):
            fold([started(), rec(2, "effect_committed", 0.0, key="k", step="a", value=1)])


class Unwinding(unittest.TestCase):
    def setUp(self) -> None:
        self.base = [
            started(),
            begin(),
            rec(3, "step_succeeded", 0.0, step="a", attempt=1, result="A"),
            begin(4, "b"),
            rec(5, "step_succeeded", 0.0, step="b", attempt=1, result="B"),
        ]

    def test_a_compensation_starts_from_a_success(self) -> None:
        state = fold(self.base + [rec(6, "compensation_started", 0.0, step="b")])
        self.assertEqual(state.status, "compensating")
        self.assertEqual(state.status_of("b"), "compensating")
        self.assertEqual(state.compensation_order, ["b"])

    def test_a_failed_step_cannot_be_compensated(self) -> None:
        with self.assertRaises(JournalError):
            fold(
                [
                    started(),
                    begin(),
                    rec(3, "attempt_failed", 0.0, step="a", attempt=1, error="x", kind="fatal"),
                    rec(4, "compensation_started", 0.0, step="a"),
                ]
            )

    def test_a_compensation_can_be_replayed(self) -> None:
        state = fold(
            self.base
            + [
                rec(6, "compensation_started", 0.0, step="b"),
                rec(7, "compensation_started", 0.0, step="b"),
                rec(8, "compensation_succeeded", 0.0, step="b", result="undo"),
            ]
        )
        self.assertEqual(state.status_of("b"), COMPENSATED)
        self.assertEqual(state.compensation_order, ["b"])
        self.assertTrue(state.steps["b"].compensated)

    def test_a_compensation_success_needs_a_start(self) -> None:
        with self.assertRaises(JournalError):
            fold(self.base + [rec(6, "compensation_succeeded", 0.0, step="b", result=None)])

    def test_a_compensation_can_fail(self) -> None:
        state = fold(
            self.base
            + [
                rec(6, "compensation_started", 0.0, step="b"),
                rec(7, "compensation_failed", 0.0, step="b", error="carrier offline"),
            ]
        )
        self.assertEqual(state.status_of("b"), COMPENSATION_FAILED)
        self.assertEqual(state.steps["b"].error, "carrier offline")

    def test_an_effect_can_be_committed_by_a_compensation(self) -> None:
        state = fold(
            self.base
            + [
                rec(6, "compensation_started", 0.0, step="b"),
                rec(7, "effect_committed", 0.0, key="refund", step="b", value=1),
            ]
        )
        self.assertEqual(state.effects, {"refund": 1})


class Finishing(unittest.TestCase):
    def setUp(self) -> None:
        self.base = [
            started(),
            begin(),
            rec(3, "step_succeeded", 0.0, step="a", attempt=1, result=None),
        ]

    def test_a_run_can_finish(self) -> None:
        state = fold(self.base + [rec(4, "run_finished", 2.0, status=SUCCEEDED, detail="")])
        self.assertEqual(state.status, SUCCEEDED)
        self.assertEqual(state.finished, 2.0)
        self.assertTrue(state.terminal)

    def test_the_status_must_be_terminal(self) -> None:
        with self.assertRaises(JournalError):
            fold(self.base + [rec(4, "run_finished", 0.0, status="running", detail="")])

    def test_a_run_cannot_succeed_with_an_attempt_in_flight(self) -> None:
        with self.assertRaises(JournalError):
            fold([started(), begin(), rec(3, "run_finished", 0.0, status=SUCCEEDED, detail="")])

    def test_a_run_cannot_finish_compensated_with_an_open_undo(self) -> None:
        base = self.base + [rec(4, "compensation_started", 0.0, step="a")]
        with self.assertRaises(JournalError):
            fold(base + [rec(5, "run_finished", 0.0, status=COMPENSATED, detail="")])

    def test_nothing_follows_the_end(self) -> None:
        with self.assertRaises(JournalError) as caught:
            fold(self.base + [rec(4, "run_finished", 0.0, status=SUCCEEDED, detail=""), begin(5, "b")])
        self.assertIn("after the run already ended", str(caught.exception))


class Counters(unittest.TestCase):
    def test_the_numbers_add_up(self) -> None:
        state = fold(
            [
                started(),
                begin(),
                rec(3, "step_succeeded", 0.0, step="a", attempt=1, result=None),
                begin(4, "b"),
                rec(5, "attempt_failed", 1.0, step="b", attempt=1, error="x", kind="retry", delay=1.0),
                begin(6, "b", attempt=2, t=2.0),
                rec(7, "attempt_failed", 2.0, step="b", attempt=2, error="x", kind="fatal"),
                rec(8, "run_finished", 2.0, status=FAILED, detail="b"),
            ]
        )
        self.assertEqual(state.attempts, 3)
        self.assertEqual(state.records, 8)
        self.assertEqual(state.status, FAILED)
        self.assertEqual(state.finished - state.started, 2.0)

    def test_an_unknown_step_reads_as_pending(self) -> None:
        self.assertEqual(fold([]).status_of("ghost"), PENDING)


if __name__ == "__main__":
    unittest.main()
