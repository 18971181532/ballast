"""A spec is rejected for what it does not say, too."""

from __future__ import annotations

import json
import unittest

from support import Case

from ballast.errors import SpecError
from ballast.spec import Retry, load, parse, resolve_args


def minimal(**extra):
    document = {"name": "demo", "steps": [{"id": "a", "activity": "work"}]}
    document.update(extra)
    return document


class Shapes(Case):
    def test_the_smallest_spec_parses(self) -> None:
        spec = parse(minimal())
        self.assertEqual(spec.name, "demo")
        self.assertEqual(spec.version, 1)
        self.assertEqual(spec.ids, ("a",))
        step = spec.step("a")
        self.assertEqual(step.activity, "work")
        self.assertEqual(step.needs, ())
        self.assertEqual(step.retry, Retry())
        self.assertIsNone(step.compensate)
        self.assertFalse(step.optional)

    def test_step_order_is_declaration_order(self) -> None:
        spec = parse(
            {
                "name": "demo",
                "steps": [
                    {"id": "c", "activity": "x", "needs": ["b"]},
                    {"id": "a", "activity": "x"},
                    {"id": "b", "activity": "x", "needs": ["a"]},
                ],
            }
        )
        self.assertEqual(spec.ids, ("c", "a", "b"))

    def test_a_step_can_have_arguments(self) -> None:
        spec = parse(
            {"name": "d", "steps": [{"id": "a", "activity": "x", "args": {"n": 1, "deep": {"k": [1, 2]}}}]}
        )
        self.assertEqual(spec.step("a").args["deep"], {"k": [1, 2]})

    def test_a_description_is_allowed(self) -> None:
        spec = parse(minimal(description="hello"))
        self.assertEqual(spec.description, "hello")

    def test_an_activity_module_is_allowed(self) -> None:
        spec = parse(minimal(activities="mod.py"))
        self.assertEqual(spec.activities, "mod.py")


class Rejections(Case):
    def assert_rejected(self, document, needle: str) -> None:
        with self.assertRaises(SpecError) as caught:
            parse(document if isinstance(document, dict) else document)
        self.assertIn(needle, str(caught.exception))

    def test_missing_name(self) -> None:
        self.assert_rejected({"steps": [{"id": "a", "activity": "x"}]}, "name")

    def test_missing_steps(self) -> None:
        self.assert_rejected({"name": "d"}, "steps")

    def test_empty_steps(self) -> None:
        self.assert_rejected({"name": "d", "steps": []}, "non-empty")

    def test_unknown_top_level_key(self) -> None:
        self.assert_rejected(minimal(step=[]), "unknown key 'step'")

    def test_unknown_step_key(self) -> None:
        self.assert_rejected(
            {"name": "d", "steps": [{"id": "a", "activity": "x", "compensaton": "y"}]},
            "compensaton",
        )

    def test_missing_activity(self) -> None:
        self.assert_rejected({"name": "d", "steps": [{"id": "a"}]}, "'activity'")

    def test_missing_id(self) -> None:
        self.assert_rejected({"name": "d", "steps": [{"activity": "x"}]}, "'id'")

    def test_a_name_with_a_space(self) -> None:
        self.assert_rejected({"name": "d d", "steps": [{"id": "a", "activity": "x"}]}, "not allowed")

    def test_duplicate_step_ids_point_at_both(self) -> None:
        document = {
            "name": "d",
            "steps": [{"id": "a", "activity": "x"}, {"id": "a", "activity": "y"}],
        }
        with self.assertRaises(SpecError) as caught:
            parse(document)
        self.assertIn("steps[0]", str(caught.exception))

    def test_an_unknown_dependency(self) -> None:
        self.assert_rejected(
            {"name": "d", "steps": [{"id": "a", "activity": "x", "needs": ["z"]}]},
            "does not exist",
        )

    def test_a_step_cannot_need_itself(self) -> None:
        self.assert_rejected(
            {"name": "d", "steps": [{"id": "a", "activity": "x", "needs": ["a"]}]}, "itself"
        )

    def test_a_cycle_is_named(self) -> None:
        document = {
            "name": "d",
            "steps": [
                {"id": "a", "activity": "x", "needs": ["c"]},
                {"id": "b", "activity": "x", "needs": ["a"]},
                {"id": "c", "activity": "x", "needs": ["b"]},
            ],
        }
        with self.assertRaises(SpecError) as caught:
            parse(document)
        self.assertIn("a -> c -> b -> a", str(caught.exception))

    def test_the_same_dependency_twice(self) -> None:
        self.assert_rejected(
            {"name": "d", "steps": [{"id": "a", "activity": "x"}, {"id": "b", "activity": "x", "needs": ["a", "a"]}]},
            "twice",
        )

    def test_a_retry_of_zero(self) -> None:
        self.assert_rejected(
            {"name": "d", "steps": [{"id": "a", "activity": "x", "retry": {"max": 0}}]}, "at least once"
        )

    def test_a_negative_backoff(self) -> None:
        self.assert_rejected(
            {"name": "d", "steps": [{"id": "a", "activity": "x", "retry": {"backoff": -1}}]},
            "negative",
        )

    def test_a_jitter_of_one(self) -> None:
        self.assert_rejected(
            {"name": "d", "steps": [{"id": "a", "activity": "x", "retry": {"jitter": 1.0}}]}, "[0, 1)"
        )

    def test_an_unknown_retry_key(self) -> None:
        self.assert_rejected(
            {"name": "d", "steps": [{"id": "a", "activity": "x", "retry": {"tries": 3}}]}, "tries"
        )

    def test_optional_must_be_a_boolean(self) -> None:
        self.assert_rejected(
            {"name": "d", "steps": [{"id": "a", "activity": "x", "optional": "yes"}]}, "true or false"
        )

    def test_arguments_must_be_an_object(self) -> None:
        self.assert_rejected(
            {"name": "d", "steps": [{"id": "a", "activity": "x", "args": [1]}]}, "object"
        )

    def test_a_version_of_zero(self) -> None:
        self.assert_rejected({"name": "d", "version": 0, "steps": [{"id": "a", "activity": "x"}]}, "1 or greater")

    def test_a_spec_that_is_not_an_object(self) -> None:
        self.assert_rejected([], "object")

    def test_error_messages_carry_the_file_and_the_path(self) -> None:
        path = self.dir / "order.json"
        path.write_text(
            json.dumps({"name": "d", "steps": [{"id": "a", "activity": "x", "retry": {"max": 0}}]}),
            encoding="utf-8",
        )
        with self.assertRaises(SpecError) as caught:
            load(path)
        self.assertIn("order.json: steps[0].retry.max", str(caught.exception))


class Digests(Case):
    def test_key_order_does_not_change_the_digest(self) -> None:
        first = parse({"name": "d", "steps": [{"id": "a", "activity": "x", "args": {"p": 1, "q": 2}}]})
        second = parse({"name": "d", "steps": [{"id": "a", "activity": "x", "args": {"q": 2, "p": 1}}]})
        self.assertEqual(first.digest(), second.digest())

    def test_defaults_can_be_written_out_loudly(self) -> None:
        quiet = parse({"name": "d", "steps": [{"id": "a", "activity": "x"}]})
        loud = parse(
            {
                "name": "d",
                "version": 1,
                "steps": [
                    {
                        "id": "a",
                        "activity": "x",
                        "args": {},
                        "needs": [],
                        "retry": {"max": 1, "backoff": 0.0, "cap": 30.0, "jitter": 0.0},
                        "compensate": None,
                        "optional": False,
                    }
                ],
            }
        )
        self.assertEqual(quiet.digest(), loud.digest())

    def test_a_changed_retry_changes_the_digest(self) -> None:
        first = parse({"name": "d", "steps": [{"id": "a", "activity": "x"}]})
        second = parse({"name": "d", "steps": [{"id": "a", "activity": "x", "retry": {"max": 2}}]})
        self.assertNotEqual(first.digest(), second.digest())

    def test_the_description_is_not_part_of_the_digest(self) -> None:
        first = parse({"name": "d", "steps": [{"id": "a", "activity": "x"}]})
        second = parse({"name": "d", "description": "words", "steps": [{"id": "a", "activity": "x"}]})
        self.assertEqual(first.digest(), second.digest())

    def test_the_digest_is_sixteen_hex_characters(self) -> None:
        digest = parse(minimal()).digest()
        self.assertEqual(len(digest), 16)
        int(digest, 16)


class Loading(Case):
    def test_load_from_a_file(self) -> None:
        path = self.dir / "spec.json"
        path.write_text(json.dumps(minimal()), encoding="utf-8")
        spec = load(path)
        self.assertEqual(spec.name, "demo")
        self.assertEqual(spec.source, str(path))

    def test_a_missing_file(self) -> None:
        with self.assertRaises(SpecError) as caught:
            load(self.dir / "nope.json")
        self.assertIn("no such file", str(caught.exception))

    def test_broken_json(self) -> None:
        path = self.dir / "spec.json"
        path.write_text("{", encoding="utf-8")
        with self.assertRaises(SpecError) as caught:
            load(path)
        self.assertIn("not valid JSON", str(caught.exception))


class Arguments(Case):
    def test_a_reference_is_replaced(self) -> None:
        args = resolve_args({"sku": "$input.sku", "nested": {"to": "$input.email"}}, {"sku": "S", "email": "e"}, "s")
        self.assertEqual(args, {"sku": "S", "nested": {"to": "e"}})

    def test_a_list_is_walked(self) -> None:
        args = resolve_args({"xs": ["$input.a", "plain"]}, {"a": 1}, "s")
        self.assertEqual(args["xs"], [1, "plain"])

    def test_the_whole_input_can_be_passed(self) -> None:
        args = resolve_args({"all": "$input"}, {"a": 1}, "s")
        self.assertEqual(args["all"], {"a": 1})

    def test_an_unknown_name_is_reported_with_its_path(self) -> None:
        with self.assertRaises(SpecError) as caught:
            resolve_args({"sku": "$input.nope"}, {}, "steps[a]")
        self.assertIn("steps[a].args.sku", str(caught.exception))

    def test_an_unknown_reference_is_reported(self) -> None:
        with self.assertRaises(SpecError) as caught:
            resolve_args({"x": "$steps.a.result"}, {}, "steps[b]")
        self.assertIn("unknown reference", str(caught.exception))

    def test_a_misspelled_reference_is_reported(self) -> None:
        with self.assertRaises(SpecError):
            resolve_args({"x": "$inpu.x"}, {}, "steps[b]")

    def test_a_dollar_that_is_not_a_reference_is_left_alone(self) -> None:
        self.assertEqual(resolve_args({"price": "$4.99"}, {}, "s"), {"price": "$4.99"})


if __name__ == "__main__":
    unittest.main()
