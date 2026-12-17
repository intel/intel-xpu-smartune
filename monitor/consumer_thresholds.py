# Copyright (c) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""When is a resource consumer worth limiting?

One place for the thresholds, shared by the batch-level test in ``res_monitor`` and the
per-candidate test in the balancer, so "big" means the same thing in both.

* A *large consumer* (A) is one app that holds a lot by itself: CPU >= 25% **or** memory >=
  15% of MemTotal.  The smallest limit we ever apply leaves an app 30% of its share, so a
  smaller app cannot relieve anything.
* *Small consumers add up* (B) when the apps that are not large still hold, together, CPU >=
  70% **or** memory >= 50% of MemTotal.  The bar is higher than for one app on purpose:
  summing several candidates clears a low bar too easily, and when the shortfall sits in page
  cache or the kernel rather than in apps the sum stays small and nothing is limited.

The batch is worth limiting when it holds a large consumer or when B holds.  A large
consumer is limited first.  The small ones behind it are limited only if B holds; the
sum for B leaves the large consumers out, otherwise one 20 GB hog would satisfy B by itself
and every small app after it would be limited again.
"""

from typing import Iterable, Tuple

CPU_PCT = 25.0                  # one app: CPU% (same unit as res_monitor's cpu_avg)
MEM_FRACTION = 0.15             # one app: share of MemTotal
AGG_CPU_PCT = 70.0              # the small ones together
AGG_MEM_FRACTION = 0.50


def is_large_consumer(cpu_pct: float, mem_gb: float, total_mem_gb: float) -> bool:
    return cpu_pct >= CPU_PCT or mem_gb >= total_mem_gb * MEM_FRACTION


def small_consumers_add_up(small: Iterable[Tuple[float, float]], total_mem_gb: float) -> bool:
    """*small* is ``(cpu_pct, mem_gb)`` of every candidate that is not a large consumer."""
    cpu = mem = 0.0
    for cpu_pct, mem_gb in small:
        cpu += cpu_pct
        mem += mem_gb
    return cpu >= AGG_CPU_PCT or mem >= total_mem_gb * AGG_MEM_FRACTION
