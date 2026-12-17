# Copyright (c) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""Which top consumers are worth limiting: one large app, or small ones that add up.

Run: python3 -m unittest discover -s balancer/test -p test_consumer_thresholds.py
"""

import os
import sys
import types
import unittest
from unittest import mock

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
for _p in (_REPO_ROOT, os.path.join(_REPO_ROOT, "balancer")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from monitor import consumer_thresholds as ct  # noqa: E402

TOTAL = 32.0   # GB


class LargeConsumerTests(unittest.TestCase):
    def test_cpu_or_memory_alone_makes_a_large_consumer(self):
        self.assertTrue(ct.is_large_consumer(25.0, 0.1, TOTAL))
        self.assertTrue(ct.is_large_consumer(1.0, 4.8, TOTAL))       # 15 % of 32 GB

    def test_below_both_is_small(self):
        self.assertFalse(ct.is_large_consumer(24.9, 4.79, TOTAL))


class SmallOnesAddUpTests(unittest.TestCase):
    def test_cpu_sum(self):
        self.assertTrue(ct.small_consumers_add_up([(20, 0.1)] * 4, TOTAL))     # 80 %
        self.assertFalse(ct.small_consumers_add_up([(20, 0.1)] * 3, TOTAL))    # 60 %

    def test_memory_sum(self):
        self.assertTrue(ct.small_consumers_add_up([(1, 4.0)] * 4, TOTAL))      # 16 GB = 50 %
        self.assertFalse(ct.small_consumers_add_up([(1, 4.0)] * 3, TOTAL))

    def test_the_bar_is_higher_than_for_one_app(self):
        self.assertGreater(ct.AGG_CPU_PCT, ct.CPU_PCT)
        self.assertGreater(ct.AGG_MEM_FRACTION, ct.MEM_FRACTION)

    def test_nothing_small_does_not_add_up(self):
        self.assertFalse(ct.small_consumers_add_up([], TOTAL))


class BatchGateTests(unittest.TestCase):
    """res_monitor._candidates_reach_threshold, on the same numbers."""

    @classmethod
    def setUpClass(cls):
        try:
            from monitor import res_monitor
        except Exception as exc:                          # pragma: no cover - heavy optional deps
            raise unittest.SkipTest(f"res_monitor not importable here: {exc}")
        cls.rm = res_monitor

    def _gate(self, procs):
        monitor = object.__new__(self.rm.ResourceMonitor)
        vm = types.SimpleNamespace(total=int(TOTAL * 1024 ** 3))
        with mock.patch.object(self.rm.psutil, "virtual_memory", return_value=vm):
            return monitor._candidates_reach_threshold(procs)

    @staticmethod
    def _p(cpu, mem):
        return {"cpu_avg": cpu, "mem_rss": mem, "names": ["x"]}

    def test_a_large_consumer_passes_the_batch(self):
        self.assertTrue(self._gate([self._p(3, 6.0), self._p(2, 0.2)]))       # 6 GB > 4.8 GB

    def test_small_ones_that_add_up_pass_the_batch(self):
        self.assertTrue(self._gate([self._p(20, 1.0) for _ in range(4)]))     # cpu 80 %

    def test_small_ones_that_do_not_add_up_fail_the_batch(self):
        self.assertFalse(self._gate([self._p(10, 1.0) for _ in range(5)]))    # cpu 50 %, mem 5 GB

    def test_empty_batch_is_not_blocked(self):
        self.assertTrue(self._gate([]))


if __name__ == "__main__":
    unittest.main()
