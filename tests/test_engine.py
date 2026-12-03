"""The engine, from the outside: what it schedules, retries, records, and replays."""

from __future__ import annotations

import unittest
from typing import Any, Dict, List

from support import Case, Rig, always, by_attempt, simple_steps

from ballast.errors import BallastError, CrashInjected, JournalError, SpecError
from ballast.journal import Fault, load
from ballast.state import COMPENSATED, FAILED, PENDING, SKIPPED, SUCCEEDED


def records(path):
    return load(path).records


def kinds(path) -> List[str]:
    return [record.type for record in records(path)]


class Basics(Case):
    def test_a_linear_run_succeeds(self) -> None:
        rig = Rig(self, simple_steps("a", "b", "c"), {"a": always(1), "b": always(2), "c": always(3)})
        state = rig.run()
        self.assertEqual(state.status, SUCCEEDED)
        self.assertEqual(state.order, ["a", "b", "c"])
        self.assertEqual(state.steps["b"].result, 2)

    def test_the_journal_begins_and_ends_where_it_should(self) -> None:
        rig = Rig(self, simple_steps("a"), {"a": always(1)})
        rig.run()
        self.assertEqual(kinds(rig.path)[0], "run_started")
        self.assertEqual(kinds(rig.path)[-1], "run_finished")

    def test_one_success_is_two_records_and_one_beginning(self) -> None:
        rig = Rig(self, simple_steps("a"), {"a": always(1)})
        rig.run()
        self.assertEqual(kinds(rig.path), ["run_started", "attempt_started", "step_succeeded", "run_finished"])

    def test_the_header_carries_the_spec_and_the_inputs(self) -> None:
        rig = Rig(self, simple_steps("a"), {"a": always(1)}, inputs={"order": "A-1"})
        rig.run()
        first = records(rig.path)[0]
        self.assertEqual(first["workflow"], "test")
        self.assertEqual(first["digest"], rig.spec.digest())
        self.assertEqual(first["input"], {"order": "A-1"})

    def test_the_state_matches_a_fresh_fold(self) -> None:
        rig = Rig(self, simple_steps("a", "b"), {"a": always(1), "b": always(2)})
        live = rig.run()
        from ballast.state import fold

        again = fold(records(rig.path))
        self.assertEqual(live.status, again.status)
        self.assertEqual(live.order, again.order)
        self.assertEqual(live.effects, again.effects)

    def test_a_finished_run_is_not_run_again(self) -> None:
        rig = Rig(self, simple_steps("a"), {"a": always(1)})
        rig.run()
        before = len(records(rig.path))
        rig.run()
        self.assertEqual(len(records(rig.path)), before)

    def test_inputs_reach_the_activity(self) -> None:
        seen: Dict[str, Any] = {}

        def grab(ctx: Any, sku: str, qty: int) -> str:
            seen["sku"] = sku
            seen["qty"] = qty
            return "ok"

        rig = Rig(
            self,
            [{"id": "a", "activity": "grab", "args": {"sku": "$input.sku", "qty": "$input.qty"}}],
            {"grab": grab},
            inputs={"sku": "SKU-1", "qty": 2},
        )
        rig.run()
        self.assertEqual(seen, {"sku": "SKU-1", "qty": 2})


class Scheduling(Case):
    def test_independent_steps_run_in_declaration_order(self) -> None:
        steps = [{"id": "b", "activity": "b"}, {"id": "a", "activity": "a"}]
        rig = Rig(self, steps, {"a": always(1), "b": always(2)})
        state = rig.run()
        self.assertEqual(state.order, ["b", "a"])

    def test_a_step_waits_for_every_need(self) -> None:
        steps = [
            {"id": "a", "activity": "a"},
            {"id": "b", "activity": "b"},
            {"id": "c", "activity": "c", "needs": ["a", "b"]},
        ]
        rig = Rig(self, steps, {"a": always(1), "b": always(2), "c": always(3)})
        state = rig.run()
        self.assertEqual(state.order[-1], "c")

    def test_an_optional_failure_does_not_end_the_run(self) -> None:
        steps = [{"id": "a", "activity": "a", "optional": True}, {"id": "b", "activity": "b"}]

        def boom(ctx: Any, **kwargs: Any) -> Any:
            raise RuntimeError("nope")

        rig = Rig(self, steps, {"a": boom, "b": always(2)})
        state = rig.run()
        self.assertEqual(state.status, SUCCEEDED)
        self.assertEqual(state.status_of("a"), FAILED)

    def test_a_required_step_behind_an_optional_failure_fails_the_run(self) -> None:
        steps = [
            {"id": "a", "activity": "a", "optional": True},
            {"id": "b", "activity": "b"},
            {"id": "c", "activity": "c", "needs": ["a"]},
        ]

        def boom(ctx: Any, **kwargs: Any) -> Any:
            raise RuntimeError("nope")

        rig = Rig(self, steps, {"a": boom, "b": always(2), "c": always(3)})
        state = rig.run()
        self.assertEqual(state.status, FAILED)
        self.assertEqual(state.status_of("c"), SKIPPED)
        self.assertEqual(state.steps["c"].error, "needs a")

    def test_a_required_failure_ends_the_run(self) -> None:
        steps = [{"id": "a", "activity": "a"}, {"id": "b", "activity": "b", "needs": ["a"]}]

        def boom(ctx: Any, **kwargs: Any) -> Any:
            raise RuntimeError("the card was declined")

        rig = Rig(self, steps, {"a": boom, "b": always(2)})
        state = rig.run()
        self.assertEqual(state.status, FAILED)
        self.assertEqual(state.status_of("b"), PENDING)
        self.assertIn("a failed", state.detail)
        self.assertIn("the card was declined", state.detail)

    def test_a_failure_detail_names_the_step(self) -> None:
        rig = Rig(self, [{"id": "charge", "activity": "x"}], {"x": lambda ctx, **k: 1 / 0})
        state = rig.run()
        self.assertIn("step charge failed", state.detail)
        self.assertIn("ZeroDivisionError", state.detail)


class Retries(Case):
    def test_a_transient_failure_is_retried(self) -> None:
        steps = [{"id": "a", "activity": "a", "retry": {"max": 3}}]
        rig = Rig(self, steps, {"a": by_attempt([1, 2], "third time lucky")})
        state = rig.run()
        self.assertEqual(state.status, SUCCEEDED)
        self.assertEqual(state.steps["a"].attempts, 3)
        self.assertEqual(state.steps["a"].result, "third time lucky")

    def test_the_retry_is_a_record(self) -> None:
        steps = [{"id": "a", "activity": "a", "retry": {"max": 2}}]
        rig = Rig(self, steps, {"a": by_attempt([1], "ok")})
        rig.run()
        failures = [record for record in records(rig.path) if record.type == "attempt_failed"]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["kind"], "retry")
        self.assertEqual(failures[0]["attempt"], 1)

    def test_a_run_of_failures_ends_the_step(self) -> None:
        steps = [{"id": "a", "activity": "a", "retry": {"max": 2}}]
        rig = Rig(self, steps, {"a": by_attempt([1, 2, 3, 4], "never")})
        state = rig.run()
        self.assertEqual(state.status, FAILED)
        self.assertEqual(state.steps["a"].attempts, 2)
        failures = [record for record in records(rig.path) if record.type == "attempt_failed"]
        self.assertEqual([f["kind"] for f in failures], ["retry", "fatal"])

    def test_fatal_is_not_retried(self) -> None:
        from ballast import Fatal

        def decline(ctx: Any, **kwargs: Any) -> Any:
            raise Fatal("card declined")

        steps = [{"id": "a", "activity": "a", "retry": {"max": 5}}]
        rig = Rig(self, steps, {"a": decline})
        state = rig.run()
        self.assertEqual(state.status, FAILED)
        self.assertEqual(state.steps["a"].attempts, 1)
        self.assertIn("Fatal: card declined", state.steps["a"].error)

    def test_backoff_doubles_and_the_clock_waits(self) -> None:
        steps = [{"id": "a", "activity": "a", "retry": {"max": 3, "backoff": 1.0}}]
        rig = Rig(self, steps, {"a": by_attempt([1, 2], "ok")})
        rig.run()
        delays = [record["delay"] for record in records(rig.path) if record.type == "attempt_failed"]
        self.assertEqual(delays, [1.0, 2.0])
        self.assertAlmostEqual(rig.clock.now(), 3.0)

    def test_backoff_is_capped(self) -> None:
        steps = [{"id": "a", "activity": "a", "retry": {"max": 4, "backoff": 10.0, "cap": 15.0}}]
        rig = Rig(self, steps, {"a": by_attempt([1, 2, 3], "ok")})
        rig.run()
        delays = [record["delay"] for record in records(rig.path) if record.type == "attempt_failed"]
        self.assertEqual(delays, [10.0, 15.0, 15.0])

    def test_jitter_is_the_same_for_the_same_seed(self) -> None:
        steps = [{"id": "a", "activity": "a", "retry": {"max": 3, "backoff": 1.0, "jitter": 0.5}}]

        def delays(seed: int):
            rig = Rig(self, steps, {"a": by_attempt([1, 2], "ok")}, seed=seed)
            rig.run()
            return [record["delay"] for record in records(rig.path) if record.type == "attempt_failed"]

        self.assertEqual(delays(5), delays(5))

    def test_jitter_depends_on_the_seed(self) -> None:
        steps = [{"id": "a", "activity": "a", "retry": {"max": 3, "backoff": 1.0, "jitter": 0.5}}]

        def delays(seed: int):
            rig = Rig(self, steps, {"a": by_attempt([1, 2], "ok")}, seed=seed)
            rig.run()
            return [record["delay"] for record in records(rig.path) if record.type == "attempt_failed"]

        self.assertNotEqual(delays(1), delays(2))

    def test_a_retry_gets_a_new_attempt_number_and_the_activity_can_see_it(self) -> None:
        seen: List[int] = []

        def watching(ctx: Any, **kwargs: Any) -> Any:
            seen.append(ctx.attempt)
            if ctx.attempt < 3:
                raise RuntimeError("again")
            return "done"

        rig = Rig(self, [{"id": "a", "activity": "watching", "retry": {"max": 3}}], {"watching": watching})
        state = rig.run()
        self.assertEqual(seen, [1, 2, 3])
        self.assertEqual(state.status, SUCCEEDED)


class Effects(Case):
    def test_an_effect_is_committed_to_the_journal(self) -> None:
        def pay(ctx: Any, **kwargs: Any) -> Any:
            return ctx.effect("pay:1", lambda key: {"id": "txn-1"})

        rig = Rig(self, [{"id": "a", "activity": "pay"}], {"pay": pay})
        state = rig.run()
        self.assertEqual(state.effects, {"pay:1": {"id": "txn-1"}})

    def test_a_committed_effect_is_not_performed_again_after_a_crash(self) -> None:
        calls = {"n": 0}

        def pay(ctx: Any, **kwargs: Any) -> Any:
            def perform(key: str) -> Any:
                calls["n"] += 1
                return {"id": "txn-1"}

            return ctx.effect("pay:1", perform)

        rig = Rig(self, [{"id": "a", "activity": "pay"}], {"pay": pay})
        with self.assertRaises(CrashInjected):
            rig.run(fault=Fault(at=4))  # 1 start, 2 attempt, 3 effect, 4 <- crash
        self.assertEqual(calls["n"], 1)
        state = rig.reopen()
        self.assertEqual(state.status, SUCCEEDED)
        self.assertEqual(calls["n"], 1)

    def test_a_crash_before_the_commit_does_perform_again(self) -> None:
        # The unavoidable window: the effect happened, the record did not.
        # The key is what makes the second call harmless downstream.
        calls = {"n": 0}

        def pay(ctx: Any, **kwargs: Any) -> Any:
            def perform(key: str) -> Any:
                calls["n"] += 1
                return {"id": "txn-1", "key": key}

            return ctx.effect("pay:1", perform)

        rig = Rig(self, [{"id": "a", "activity": "pay"}], {"pay": pay})
        with self.assertRaises(CrashInjected):
            rig.run(fault=Fault(at=3))  # 1 start, 2 attempt, 3 effect <- crash
        self.assertEqual(calls["n"], 1)
        state = rig.reopen()
        self.assertEqual(state.status, SUCCEEDED)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(state.effects), 1)
        self.assertEqual(state.effects["pay:1"]["key"], "pay:1")

    def test_two_steps_cannot_share_a_key(self) -> None:
        def use(ctx: Any, **kwargs: Any) -> Any:
            return ctx.effect("shared", lambda key: "value")

        steps = [{"id": "a", "activity": "use"}, {"id": "b", "activity": "use"}]
        rig = Rig(self, steps, {"use": use})
        with self.assertRaises(BallastError) as caught:
            rig.run()
        self.assertIn("belongs to step", str(caught.exception))

    def test_a_result_that_cannot_be_journaled_is_refused(self) -> None:
        rig = Rig(self, [{"id": "a", "activity": "a"}], {"a": always(object())})
        with self.assertRaises(JournalError):
            rig.run()


class Resuming(Case):
    def test_a_crash_before_the_success_replays_the_same_attempt(self) -> None:
        steps = [{"id": "a", "activity": "a", "retry": {"max": 2}}]
        rig = Rig(self, steps, {"a": by_attempt([], "ok")})
        with self.assertRaises(CrashInjected):
            rig.run(fault=Fault(at=3))
        state = rig.reopen()
        self.assertEqual(state.status, SUCCEEDED)
        self.assertEqual(state.steps["a"].attempts, 1)
        starts = [record for record in records(rig.path) if record.type == "attempt_started"]
        self.assertEqual([record["attempt"] for record in starts], [1, 1])

    def test_a_crash_a_replay_does_not_spend_the_retry_budget(self) -> None:
        # Every attempt fails except the last one the budget allows; a crash in
        # each of them must still end in success.
        steps = [{"id": "a", "activity": "a", "retry": {"max": 2}}]
        rig = Rig(self, steps, {"a": by_attempt([1], "ok")})
        with self.assertRaises(CrashInjected):
            rig.run(fault=Fault(at=5))  # crash inside attempt 2
        state = rig.reopen()
        self.assertEqual(state.status, SUCCEEDED)
        self.assertEqual(state.steps["a"].attempts, 2)

    def test_a_crash_before_the_end_does_not_rerun_the_steps(self) -> None:
        rig = Rig(self, simple_steps("a", "b"), {"a": always(1), "b": always(2)})
        rig.run()
        total = len(records(rig.path))
        rig2 = Rig(self, simple_steps("a", "b"), {"a": always(1), "b": always(2)})
        with self.assertRaises(CrashInjected):
            rig2.run(fault=Fault(at=total))
        state = rig2.reopen()
        self.assertEqual(state.status, SUCCEEDED)
        self.assertEqual(kinds(rig2.path)[-1], "run_finished")
        self.assertEqual(sum(1 for kind in kinds(rig2.path) if kind == "step_succeeded"), 2)
        self.assertEqual(sum(1 for kind in kinds(rig2.path) if kind == "attempt_started"), 2)

    def test_a_crash_before_anything_starts_begins_again(self) -> None:
        rig = Rig(self, simple_steps("a"), {"a": always(1)})
        with self.assertRaises(CrashInjected):
            rig.run(fault=Fault(at=1))
        self.assertEqual(load(rig.path).records, [])
        state = rig.reopen()
        self.assertEqual(state.status, SUCCEEDED)

    def test_a_changed_spec_cannot_resume(self) -> None:
        rig = Rig(self, simple_steps("a"), {"a": always(1)})
        with self.assertRaises(CrashInjected):
            rig.run(fault=Fault(at=2))
        rig.spec = rig.spec.__class__(
            name=rig.spec.name,
            version=2,
            steps=rig.spec.steps,
        )
        with self.assertRaises(SpecError) as caught:
            rig.reopen()
        self.assertIn("the spec has changed", str(caught.exception))

    def test_another_runs_journal_cannot_be_resumed(self) -> None:
        rig = Rig(self, simple_steps("a"), {"a": always(1)})
        with self.assertRaises(CrashInjected):
            rig.run(fault=Fault(at=2))
        with self.assertRaises(SpecError) as caught:
            rig.reopen(run_id="r-other")
        self.assertIn("belongs to run", str(caught.exception))

    def test_an_unknown_activity_is_refused_before_anything_is_written(self) -> None:
        rig = Rig(self, [{"id": "a", "activity": "missing"}], {})
        with self.assertRaises(SpecError) as caught:
            rig.run()
        self.assertIn("unknown activity", str(caught.exception))
        self.assertEqual(load(rig.path).records, [])

    def test_a_bad_argument_template_is_not_an_attempt(self) -> None:
        rig = Rig(
            self,
            [{"id": "a", "activity": "a", "args": {"x": "$input.missing"}}],
            {"a": always(1)},
        )
        with self.assertRaises(SpecError):
            rig.run()
        self.assertEqual([kind for kind in kinds(rig.path) if kind == "attempt_started"], [])


class Compensation(Case):
    def test_a_failed_run_unwinds_in_reverse(self) -> None:
        steps = [
            {"id": "a", "activity": "a", "compensate": "undo"},
            {"id": "b", "activity": "b", "needs": ["a"], "compensate": "undo"},
            {"id": "c", "activity": "c", "needs": ["b"]},
        ]

        def boom(ctx: Any, **kwargs: Any) -> Any:
            raise RuntimeError("carrier refused")

        rig = Rig(self, steps, {"a": always(1), "b": always(2), "c": boom, "undo": always("undone")})
        state = rig.run()
        self.assertEqual(state.status, COMPENSATED)
        self.assertEqual(state.compensation_order, ["b", "a"])
        self.assertEqual(state.order, ["a", "b"])

    def test_a_step_without_a_compensation_is_left_alone(self) -> None:
        steps = [
            {"id": "a", "activity": "a"},
            {"id": "b", "activity": "b", "needs": ["a"], "compensate": "undo"},
            {"id": "c", "activity": "c", "needs": ["b"]},
        ]

        def boom(ctx: Any, **kwargs: Any) -> Any:
            raise RuntimeError("no")

        rig = Rig(self, steps, {"a": always(1), "b": always(2), "c": boom, "undo": always("x")})
        state = rig.run()
        self.assertEqual(state.compensation_order, ["b"])

    def test_a_compensation_receives_the_result_it_undoes(self) -> None:
        seen: Dict[str, Any] = {}

        def undo(ctx: Any, result: Any) -> str:
            seen["result"] = result
            return "undone"

        steps = [
            {"id": "a", "activity": "a", "compensate": "undo"},
            {"id": "b", "activity": "b", "needs": ["a"]},
        ]

        def boom(ctx: Any, **kwargs: Any) -> Any:
            raise RuntimeError("no")

        rig = Rig(self, steps, {"a": always({"id": "res-1"}), "b": boom, "undo": undo})
        rig.run()
        self.assertEqual(seen["result"], {"id": "res-1"})

    def test_a_failed_undo_does_not_stop_the_others(self) -> None:
        def undo(ctx: Any, result: Any) -> Any:
            if result == 2:
                raise RuntimeError("the carrier is offline")
            return "undone"

        steps = [
            {"id": "a", "activity": "a", "compensate": "undo"},
            {"id": "b", "activity": "b", "needs": ["a"], "compensate": "undo"},
            {"id": "c", "activity": "c", "needs": ["b"]},
        ]

        def boom(ctx: Any, **kwargs: Any) -> Any:
            raise RuntimeError("no")

        rig = Rig(self, steps, {"a": always(1), "b": always(2), "c": boom, "undo": undo})
        state = rig.run()
        self.assertEqual(state.status, "compensation_failed")
        self.assertEqual(state.status_of("b"), "compensation_failed")
        self.assertEqual(state.status_of("a"), COMPENSATED)
        self.assertIn("could not undo: b", state.detail)

    def test_a_run_that_never_succeeded_has_nothing_to_undo(self) -> None:
        def boom(ctx: Any, **kwargs: Any) -> Any:
            raise RuntimeError("no")

        steps = [{"id": "a", "activity": "a", "compensate": "undo"}]
        rig = Rig(self, steps, {"a": boom, "undo": always("x")})
        state = rig.run()
        self.assertEqual(state.status, FAILED)
        self.assertEqual(state.compensation_order, [])
        self.assertNotIn("compensation_started", kinds(rig.path))

    def test_a_crash_inside_an_undo_replays_it(self) -> None:
        steps = [
            {"id": "a", "activity": "a", "compensate": "undo"},
            {"id": "b", "activity": "b", "needs": ["a"]},
        ]

        def boom(ctx: Any, **kwargs: Any) -> Any:
            raise RuntimeError("no")

        calls = {"n": 0}

        def undo(ctx: Any, result: Any) -> Any:
            calls["n"] += 1
            return ctx.effect("undo:a", lambda key: "undone")

        rig = Rig(self, steps, {"a": always(1), "b": boom, "undo": undo})
        rig.run()
        total = len(records(rig.path))
        rig2 = Rig(self, steps, {"a": always(1), "b": boom, "undo": undo})
        with self.assertRaises(CrashInjected):
            rig2.run(fault=Fault(at=total - 1))
        state = rig2.reopen()
        self.assertEqual(state.status, COMPENSATED)
        self.assertEqual(state.compensation_order, ["a"])
        self.assertEqual(state.effects, {"undo:a": "undone"})


if __name__ == "__main__":
    unittest.main()
