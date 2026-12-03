"""The demo, run the way a stranger would run it — once, for all the checks."""

from __future__ import annotations

import io
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from ballast.cli import main


class Demo(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="ballast-demo-test-")
        cls.dir = Path(cls._tmp.name)
        cls.out = io.StringIO()
        with redirect_stdout(cls.out):
            cls.code = main(["demo", "--store", str(cls.dir / "store"), "--color", "never"])
        cls.text = cls.out.getvalue()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_it_succeeds(self) -> None:
        self.assertEqual(self.code, 0, self.text[-1500:])

    def test_it_shows_both_orders(self) -> None:
        self.assertIn("── order ", self.text)
        self.assertIn("── order-bad ", self.text)
        self.assertIn("carrier does not serve", self.text)

    def test_the_second_order_unwinds(self) -> None:
        self.assertIn("compensated", self.text)
        self.assertIn("2 compensations", self.text)

    def test_it_sweeps_both_specs(self) -> None:
        self.assertIn("crash sweep · order", self.text)
        self.assertIn("crash sweep · order-bad", self.text)
        self.assertEqual(len(re.findall(r"crash points", self.text)), 2)

    def test_every_sweep_point_agrees(self) -> None:
        self.assertNotIn("MISMATCH", self.text)
        self.assertNotIn("differs", self.text)
        for identical, total in re.findall(r"(\d+)/(\d+) identical outcomes", self.text):
            self.assertEqual(identical, total)
        for verified, total in re.findall(r"(\d+)/(\d+) journals verified", self.text):
            self.assertEqual(verified, total)

    def test_it_counts_knocks_and_effects(self) -> None:
        match = re.search(r"(\d+) knocks on the door, (\d+) things happened", self.text)
        self.assertIsNotNone(match)
        self.assertGreater(int(match.group(1)), int(match.group(2)))

    def test_the_journals_are_left_behind(self) -> None:
        runs = list((self.dir / "store" / "demo").glob("*/journal.jsonl"))
        self.assertGreaterEqual(len(runs), 2)


if __name__ == "__main__":
    unittest.main()
