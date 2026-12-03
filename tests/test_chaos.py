"""The sweep: die before every write, and compare what came out."""

from __future__ import annotations

import unittest
from typing import Any, Dict, List

from support import Case

from ballast.activities import Registry
from ballast.chaos import sweep
from ballast.spec import parse

STEPS = [
    {"id": "a", "activity": "a", "compensate": "undo"},
    {"id": "b", "activity": "b", "needs": ["a"], "compensate": "undo"},
    {"id": "c", "activity": "c", "needs": ["b"]},
]
SPEC = parse({"name": "sweep-demo", "steps": STEPS})


class World:
    """An external system that outlives a crash and de-duplicates by key."""

    def __init__(self) -> None:
        self.entries: Dict[str, Any] = {}
        self.calls = 0

    def commit(self, key: str) -> Dict[str, Any]:
        self.calls += 1
        if key not in self.entries:
            self.entries[key] = {"id": "x-" + key}
        return self.entries[key]


def factory(explode: bool):
    def make_env(directory):
        world = World()
        registry = Registry()

        def a(ctx: Any, **kwargs: Any) -> Any:
            return ctx.effect(f"a:{ctx.run}", lambda key: world.commit(key))

        def b(ctx: Any, **kwargs: Any) -> Any:
            return ctx.effect(f"b:{ctx.run}", lambda key: world.commit(key))

        def c(ctx: Any, **kwargs: Any) -> Any:
            if explode:
                raise RuntimeError("the carrier said no")
            return "done"

        def undo(ctx: Any, result: Any) -> Any:
            return ctx.effect(f"undo:{result['id']}", lambda key: world.commit(key))

        registry.add("a", a)
        registry.add("b", b)
        registry.add("c", c)
        registry.add("undo", undo)
        return registry, lambda: {"keys": sorted(world.entries), "calls": world.calls}

    return make_env


class Happy(Case):
    def report(self):
        return sweep(SPEC, self.dir / "sweep", factory(False), seed=3)

    def test_every_crash_point_ends_the_same_way(self) -> None:
        report = self.report()
        self.assertTrue(report.ok, [point.note for point in report.points if not point.matches])
        self.assertEqual(report.identical, len(report.points))

    def test_the_number_of_points_is_the_number_of_writes(self) -> None:
        report = self.report()
        self.assertEqual(report.writes, self._clean_records())
        self.assertEqual(len(report.points), report.writes)
        self.assertEqual([point.at for point in report.points], list(range(1, report.writes + 1)))

    def _clean_records(self) -> int:
        from ballast.journal import load

        return len(load(self.dir / "sweep" / "clean" / "journal.jsonl").records)

    def test_every_recovered_journal_verifies(self) -> None:
        report = self.report()
        self.assertEqual(report.verified, len(report.points))

    def test_the_baseline_is_the_clean_run(self) -> None:
        report = self.report()
        self.assertIsNotNone(report.baseline)
        self.assertIsNone(report.baseline.at)
        self.assertEqual(report.baseline.status, "succeeded")
        self.assertEqual(report.baseline.label, "clean")

    def test_some_crash_points_knock_twice_but_commit_once(self) -> None:
        report = self.report()
        doubled = [point for point in report.points if point.calls > point.keys]
        self.assertTrue(doubled, "the sweep should hit the window between effect and record")
        for point in doubled:
            self.assertTrue(point.matches)

    def test_the_summary_counts_both_questions(self) -> None:
        summary = self.report().summary()
        self.assertIn("identical outcomes", summary)
        self.assertIn("journals verified", summary)

    def test_points_can_be_limited(self) -> None:
        report = sweep(SPEC, self.dir / "subset", factory(False), seed=3, points=[1, 2, 3])
        self.assertEqual([point.at for point in report.points], [1, 2, 3])


class Unwinding(Case):
    def test_a_crash_inside_the_saga_still_unwinds_once(self) -> None:
        report = sweep(SPEC, self.dir / "sweep", factory(True), seed=3)
        self.assertTrue(report.ok, [point.note for point in report.points if not point.matches])
        self.assertEqual(report.baseline.status, "compensated")
        self.assertEqual(report.verified, len(report.points))

    def test_the_external_system_ends_with_one_entry_per_key_at_every_point(self) -> None:
        report = sweep(SPEC, self.dir / "sweep", factory(True), seed=3)
        for point in report.points:
            self.assertEqual(point.keys, report.baseline.keys, f"crash at {point.at}")


if __name__ == "__main__":
    unittest.main()
