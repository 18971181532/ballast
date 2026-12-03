"""The journal's two rules: a newline commits, and numbering has no holes."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from support import Case, write_journal

from ballast.errors import CrashInjected, JournalError
from ballast.journal import Journal, Load, load


class AppendAndRead(Case):
    def test_a_record_round_trips(self) -> None:
        with Journal(self.path()) as journal:
            journal.append("run_started", 1.25, run="r-1", workflow="demo", digest="abc", input={}, seed=0)
        loaded = load(self.path())
        self.assertEqual(len(loaded.records), 1)
        record = loaded.records[0]
        self.assertEqual(record.seq, 1)
        self.assertEqual(record.type, "run_started")
        self.assertEqual(record.t, 1.25)
        self.assertEqual(record["run"], "r-1")
        self.assertEqual(loaded.torn, 0)

    def test_the_file_is_one_json_object_per_line(self) -> None:
        with Journal(self.path()) as journal:
            journal.append("run_started", 0.0, run="r", workflow="w", digest="d", input={}, seed=0)
            journal.append("attempt_started", 0.0, step="a", attempt=1)
        lines = self.path().read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            json.loads(line)

    def test_sequence_numbers_continue_after_reopening(self) -> None:
        journal = Journal(self.path())
        journal.append("run_started", 0.0, run="r", workflow="w", digest="d", input={}, seed=0)
        journal.close()
        with Journal(self.path()) as second:
            self.assertEqual(second.seq, 1)
            record = second.append("attempt_started", 0.0, step="a", attempt=1)
            self.assertEqual(record.seq, 2)

    def test_unicode_survives(self) -> None:
        with Journal(self.path()) as journal:
            journal.append("effect_committed", 0.0, key="键", step="s", value={"名": "值"})
        self.assertEqual(load(self.path()).records[0]["key"], "键")

    def test_every_record_is_fsynced(self) -> None:
        calls = []
        with mock.patch("ballast.journal.os.fsync", side_effect=lambda fd: calls.append(fd)):
            with Journal(self.path()) as journal:
                journal.append("run_started", 0.0, run="r", workflow="w", digest="d", input={}, seed=0)
                journal.append("attempt_started", 0.0, step="a", attempt=1)
        self.assertEqual(len(calls), 2)

    def test_a_non_serialisable_value_is_refused_before_it_is_written(self) -> None:
        with Journal(self.path()) as journal:
            with self.assertRaises(JournalError):
                journal.append("step_succeeded", 0.0, step="a", attempt=1, result=object())
        self.assertEqual(load(self.path()).records, [])

    def test_nan_is_refused(self) -> None:
        with Journal(self.path()) as journal:
            with self.assertRaises(JournalError):
                journal.append("step_succeeded", 0.0, step="a", attempt=1, result=float("nan"))

    def test_an_unknown_record_type_is_refused(self) -> None:
        with Journal(self.path()) as journal:
            with self.assertRaises(JournalError):
                journal.append("made_up", 0.0, step="a")


class TornTails(Case):
    def test_a_partial_last_line_is_dropped_and_counted(self) -> None:
        with Journal(self.path()) as journal:
            journal.append("run_started", 0.0, run="r", workflow="w", digest="d", input={}, seed=0)
        with self.path().open("ab") as handle:
            fragment = b'{"seq":2,"type":"attempt_st'
            handle.write(fragment)
        loaded = load(self.path())
        self.assertEqual(len(loaded.records), 1)
        self.assertEqual(loaded.torn, len(fragment))

    def test_a_file_of_only_a_partial_line_is_an_empty_journal(self) -> None:
        fragment = b'{"seq":1,"type":"run'
        self.path().write_bytes(fragment)
        loaded = load(self.path())
        self.assertEqual(loaded.records, [])
        self.assertEqual(loaded.torn, len(fragment))

    def test_a_partial_line_after_a_complete_one_is_ignored(self) -> None:
        with Journal(self.path()) as journal:
            journal.append("run_started", 0.0, run="r", workflow="w", digest="d", input={}, seed=0)
        data = self.path().read_bytes()
        self.path().write_bytes(data + b'{"seq":2')
        self.assertEqual(len(load(self.path()).records), 1)

    def test_a_corrupt_line_in_the_middle_is_not_ignored(self) -> None:
        with Journal(self.path()) as journal:
            journal.append("run_started", 0.0, run="r", workflow="w", digest="d", input={}, seed=0)
            journal.append("attempt_started", 0.0, step="a", attempt=1)
        lines = self.path().read_text(encoding="utf-8").splitlines()
        lines[0] = "{not json"
        self.path().write_text("\n".join(lines) + "\n", encoding="utf-8")
        with self.assertRaises(JournalError) as caught:
            load(self.path())
        self.assertIn("line 1", str(caught.exception))

    def test_a_blank_line_is_not_ignored(self) -> None:
        with Journal(self.path()) as journal:
            journal.append("run_started", 0.0, run="r", workflow="w", digest="d", input={}, seed=0)
        with self.path().open("ab") as handle:
            handle.write(b"\n")
        with self.assertRaises(JournalError):
            load(self.path())


class Rejections(Case):
    def test_a_hole_in_the_numbering_rejects_the_file(self) -> None:
        write_journal(
            self.path(),
            [
                ("run_started", 0.0, {"run": "r", "workflow": "w", "digest": "d", "input": {}, "seed": 0}),
                ("attempt_started", 0.0, {"step": "a", "attempt": 1}),
            ],
        )
        lines = self.path().read_text(encoding="utf-8").splitlines()
        second = json.loads(lines[1])
        second["seq"] = 3
        self.path().write_text(lines[0] + "\n" + json.dumps(second) + "\n", encoding="utf-8")
        with self.assertRaises(JournalError) as caught:
            load(self.path())
        self.assertIn("without holes", str(caught.exception))

    def test_a_record_without_a_type_is_rejected(self) -> None:
        self.path().write_text('{"seq":1,"t":0}\n', encoding="utf-8")
        with self.assertRaises(JournalError):
            load(self.path())

    def test_an_unknown_type_is_rejected_on_read(self) -> None:
        self.path().write_text('{"seq":1,"type":"nope","t":0}\n', encoding="utf-8")
        with self.assertRaises(JournalError) as caught:
            load(self.path())
        self.assertIn("unknown record type", str(caught.exception))

    def test_a_boolean_sequence_number_is_rejected(self) -> None:
        self.path().write_text('{"seq":true,"type":"run_started","t":0}\n', encoding="utf-8")
        with self.assertRaises(JournalError):
            load(self.path())

    def test_a_string_time_is_rejected(self) -> None:
        self.path().write_text('{"seq":1,"type":"run_started","t":"now"}\n', encoding="utf-8")
        with self.assertRaises(JournalError):
            load(self.path())


class Faults(Case):
    def test_a_fault_stops_before_the_named_write(self) -> None:
        from ballast.journal import Fault

        journal = Journal(self.path(), fault=Fault(at=3))
        journal.append("run_started", 0.0, run="r", workflow="w", digest="d", input={}, seed=0)
        journal.append("attempt_started", 0.0, step="a", attempt=1)
        with self.assertRaises(CrashInjected):
            journal.append("step_succeeded", 0.0, step="a", attempt=1, result=1)
        journal.close()
        self.assertEqual(len(load(self.path()).records), 2)

    def test_a_fault_at_one_leaves_an_empty_journal(self) -> None:
        from ballast.journal import Fault

        journal = Journal(self.path(), fault=Fault(at=1))
        with self.assertRaises(CrashInjected):
            journal.append("run_started", 0.0, run="r", workflow="w", digest="d", input={}, seed=0)
        journal.close()
        self.assertEqual(load(self.path()).records, [])

    def test_a_fault_that_never_fires_does_nothing(self) -> None:
        from ballast.journal import Fault

        with Journal(self.path(), fault=Fault(at=99)) as journal:
            journal.append("run_started", 0.0, run="r", workflow="w", digest="d", input={}, seed=0)
        self.assertEqual(len(load(self.path()).records), 1)

    def test_the_fault_counts_beyond_the_crash(self) -> None:
        from ballast.journal import Fault

        fault = Fault(at=1)
        journal = Journal(self.path(), fault=fault)
        with self.assertRaises(CrashInjected):
            journal.append("run_started", 0.0, run="r", workflow="w", digest="d", input={}, seed=0)
        journal.close()
        self.assertEqual(fault.writes, 1)


class Emptiness(Case):
    def test_a_missing_file_loads_as_empty(self) -> None:
        self.assertEqual(load(self.dir / "nope.jsonl"), Load())

    def test_a_zero_byte_file_loads_as_empty(self) -> None:
        self.path().write_bytes(b"")
        loaded = load(self.path())
        self.assertEqual(loaded.records, [])
        self.assertEqual(loaded.torn, 0)

    def test_an_empty_journal_is_falsey(self) -> None:
        self.assertFalse(Load())
        self.assertFalse(Load(records=[], torn=3))


if __name__ == "__main__":
    unittest.main()
