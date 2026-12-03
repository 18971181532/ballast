#!/usr/bin/env python3
"""Run the whole suite from a checkout, with nothing installed.

    python run_tests.py
    python run_tests.py -v
"""

from __future__ import annotations

import sys
import unittest


def main() -> int:
    suite = unittest.TestLoader().discover("tests", top_level_dir="tests")
    runner = unittest.TextTestRunner(verbosity=2 if "-v" in sys.argv else 1)
    return 0 if runner.run(suite).wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
