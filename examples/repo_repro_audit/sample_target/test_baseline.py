"""Baseline passing tests for the sample target."""

from __future__ import annotations

import unittest

from ledger import clamp_rate, split_evenly


class BaselineLedgerTest(unittest.TestCase):
    def test_clamp_rate_bounds(self) -> None:
        self.assertEqual(clamp_rate(5.0, 0.0, 10.0), 5.0)
        self.assertEqual(clamp_rate(-2.0, 0.0, 10.0), 0.0)

    def test_split_evenly_divisible(self) -> None:
        self.assertEqual(split_evenly(100, 4), [25, 25, 25, 25])


if __name__ == "__main__":
    unittest.main()
