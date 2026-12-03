"""The CLI: exit codes, and the fact that it can be looked at without colour."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from support import Case

from ballast.cli import main

MODULE = '''
def fast(ctx, **kwargs):
    return "ok"


def boom(ctx, **kwargs):
    raise RuntimeError("the card was declined")


def undo(ctx, **kwargs):
    return "undone"


def register(registry, options):
    registry.add("fast", fast)
    registry.add("boom", boom)
    registry.add("undo", undo)
'''


def invoke(*argv: str):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


class Base(Case):
    def setUp(self) -> None:
        super().setUp()
        self.store = self.dir / "store"
        (self.dir / "acts.py").write_text(MODULE, encoding="utf-8")
        self.spec = self.write(
            "mini.json",
            {"name": "mini", "activities": "acts.py", "steps": [{"id": "a", "activity": "fast"}]},
        )
        self.other = self.write(
            "other.json",
            {
                "name": "other",
                "activities": "acts.py",
                "steps": [{"id": "a", "activity": "fast"}, {"id": "b", "activity": "fast", "needs": ["a"]}],
            },
        )
        self.failing = self.write(
            "failing.json",
            {
                "name": "failing",
                "activities": "acts.py",
                "steps": [{"id": "a", "activity": "fast"}, {"id": "b", "activity": "boom", "needs": ["a"]}],
            },
        )

    def write(self, name: str, document) -> Path:
        path = self.dir / name
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def run_ok(self, spec: Path, run_id: str = "r-fixed") -> None:
        code, out, err = invoke(
            "--store", str(self.store), "--color", "never", "run", str(spec), "--run-id", run_id
        )
        self.assertEqual(code, 0, out + err)


class Basics(Base):
    def test_version(self) -> None:
        code, out, _ = invoke("version")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("ballast "))

    def test_a_run_succeeds_and_says_so(self) -> None:
        code, out, _ = invoke(
            "--store", str(self.store), "--color", "never", "run", str(self.spec), "--run-id", "r-1"
        )
        self.assertEqual(code, 0)
        self.assertIn("succeeded", out)
        self.assertIn("mini · r-1", out)

    def test_a_run_writes_a_journal_and_a_spec_copy(self) -> None:
        self.run_ok(self.spec)
        directory = self.store / "runs" / "r-fixed"
        self.assertTrue((directory / "journal.jsonl").exists())
        copy = json.loads((directory / "spec.json").read_text(encoding="utf-8"))
        self.assertTrue(Path(copy["activities"]).is_absolute())

    def test_json_output_is_json(self) -> None:
        code, out, _ = invoke(
            "--store", str(self.store), "run", str(self.spec), "--run-id", "r-j", "--json"
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual(payload["steps"]["a"]["attempts"], 1)

    def test_inputs_reach_the_run(self) -> None:
        code, _, _ = invoke(
            "--store", str(self.store), "run", str(self.spec), "--run-id", "r-i", "--input", "n=3"
        )
        self.assertEqual(code, 0)
        from ballast.journal import load

        record = load(self.store / "runs" / "r-i" / "journal.jsonl").records[0]
        self.assertEqual(record["input"], {"n": 3})

    def test_an_input_that_keeps_its_leading_zero_stays_a_string(self) -> None:
        code, _, err = invoke(
            "--store", str(self.store), "run", str(self.spec), "--run-id", "r-z", "--input", "sku=007"
        )
        self.assertEqual(code, 0, err)
        from ballast.journal import load

        self.assertEqual(load(self.store / "runs" / "r-z" / "journal.jsonl").records[0]["input"]["sku"], "007")


class Inspection(Base):
    def test_status_after_a_run(self) -> None:
        self.run_ok(self.spec)
        code, out, _ = invoke("--store", str(self.store), "status", "r-fixed")
        self.assertEqual(code, 0)
        self.assertIn("succeeded", out)

    def test_status_as_json(self) -> None:
        self.run_ok(self.spec)
        code, out, _ = invoke("--store", str(self.store), "status", "r-fixed", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["workflow"], "mini")

    def test_log_lists_records(self) -> None:
        self.run_ok(self.spec)
        code, out, _ = invoke("--store", str(self.store), "log", "r-fixed")
        self.assertEqual(code, 0)
        self.assertIn("run_started", out)
        self.assertIn("step_succeeded", out)

    def test_log_as_json_is_a_list_of_records(self) -> None:
        self.run_ok(self.spec)
        code, out, _ = invoke("--store", str(self.store), "log", "r-fixed", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)[0]["type"], "run_started")

    def test_runs_lists_the_store(self) -> None:
        self.run_ok(self.spec)
        code, out, _ = invoke("--store", str(self.store), "runs")
        self.assertEqual(code, 0)
        self.assertIn("r-fixed", out)

    def test_verify_accepts_a_good_journal(self) -> None:
        self.run_ok(self.spec)
        code, out, _ = invoke("--store", str(self.store), "verify", "r-fixed")
        self.assertEqual(code, 0)
        self.assertIn("journal ok", out)

    def test_verify_rejects_a_different_spec(self) -> None:
        self.run_ok(self.spec)
        code, out, _ = invoke("--store", str(self.store), "verify", "r-fixed", "--spec", str(self.other))
        self.assertEqual(code, 3)
        self.assertIn("rejected", out)

    def test_no_colour_means_no_escapes(self) -> None:
        self.run_ok(self.spec)
        code, out, _ = invoke("--store", str(self.store), "--color", "never", "status", "r-fixed")
        self.assertNotIn("\x1b[", out)


class Crashes(Base):
    def test_a_crash_exits_seventy_and_resume_finishes_the_run(self) -> None:
        code, out, err = invoke(
            "--store", str(self.store), "--color", "never", "run", str(self.spec),
            "--run-id", "r-c", "--crash-at", "3",
        )
        self.assertEqual(code, 70)
        self.assertIn("stopped before journal write #3", err)
        self.assertIn("2 record(s) are on disk", err)

        code, out, _ = invoke("--store", str(self.store), "--color", "never", "resume", "r-c")
        self.assertEqual(code, 0)
        self.assertIn("succeeded", out)

    def test_resume_does_not_start_over(self) -> None:
        invoke("--store", str(self.store), "run", str(self.spec), "--run-id", "r-d", "--crash-at", "3")
        invoke("--store", str(self.store), "resume", "r-d")
        from ballast.journal import load

        records = load(self.store / "runs" / "r-d" / "journal.jsonl").records
        self.assertEqual([record.type for record in records].count("run_started"), 1)
        self.assertEqual(records[-1].type, "run_finished")

    def test_crash_subcommand_stops_and_finishes(self) -> None:
        code, out, err = invoke(
            "--store", str(self.store), "--color", "never", "crash", str(self.spec), "--at", "2"
        )
        self.assertEqual(code, 0, out + err)
        self.assertIn("crashed before write #2", err)
        self.assertIn("succeeded", out)

    def test_a_failing_run_exits_one(self) -> None:
        code, out, _ = invoke(
            "--store", str(self.store), "--color", "never", "run", str(self.failing), "--run-id", "r-f"
        )
        self.assertEqual(code, 1)
        self.assertIn("failed", out)

    def test_sweep_reports_every_point(self) -> None:
        code, out, _ = invoke(
            "--store", str(self.store), "--color", "never", "sweep", str(self.spec)
        )
        self.assertEqual(code, 0, out)
        self.assertIn("identical outcomes", out)


class Refusals(Base):
    def test_a_missing_spec_is_a_usage_error(self) -> None:
        code, _, err = invoke("--store", str(self.store), "run", str(self.dir / "nope.json"))
        self.assertEqual(code, 2)
        self.assertIn("no such file", err)

    def test_a_broken_spec_is_a_usage_error(self) -> None:
        path = self.dir / "broken.json"
        path.write_text('{"name": "x", "steps": [{"id": "a"}]}', encoding="utf-8")
        code, _, err = invoke("--store", str(self.store), "run", str(path))
        self.assertEqual(code, 2)
        self.assertIn("activity", err)

    def test_an_unknown_run_is_refused(self) -> None:
        code, _, err = invoke("--store", str(self.store), "status", "r-ghost")
        self.assertEqual(code, 1)
        self.assertIn("no run", err)

    def test_an_existing_run_id_is_refused(self) -> None:
        self.run_ok(self.spec)
        code, _, err = invoke("--store", str(self.store), "run", str(self.spec), "--run-id", "r-fixed")
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)

    def test_an_unknown_command_is_refused_by_argparse(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            invoke("nonsense")
        self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
