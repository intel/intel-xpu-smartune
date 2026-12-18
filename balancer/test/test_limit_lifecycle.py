# Copyright (c) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the auto-limit lifecycle in balancer/balancer/balancer.py.

Two things the pressure loop has to keep straight, both of which have gone wrong
against real hardware:

* **Whose candidate batch is this?**  The sys (CPU/memory) and disk-IO channels
  park their top-consumer candidates in the same ``_MonitorLoopState`` slot, and
  the disk channel deliberately *holds* an unconsumed batch while it sits at
  "high".  A batch spent by the other channel -- or by a later episode of its own
  channel -- caps an app that nobody measured as a hog for the pressure at hand;
  in the field this showed up as a CPU/memory critical trying to cap a scope from
  a disk-IO test that had exited hours earlier.

* **Whose limit is being lifted?**  Under the separated policy the two channels
  recover on independent timers (``STABLE_PERIOD`` / ``STABLE_DISK_IO_PERIOD``),
  so a restore driven by one timer must not hand back the other channel's cap,
  and must act on an app that actually carries the channel it is restoring.

Both are exercised on a stub instance -- constructing a real ``DynamicBalancer``
would start BPF and cgroup machinery unrelated to the decisions under test.

Run:  python3 balancer/test/test_limit_lifecycle.py
"""

import os
import queue
import sys
import threading
import time
import types
import unittest
from unittest import mock

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
for path in (_REPO_ROOT, os.path.join(_REPO_ROOT, "balancer")):
    if path not in sys.path:
        sys.path.insert(0, path)

import balancer.balancer as balancer_mod  # noqa: E402
import balance_service as balance_service_mod  # noqa: E402
import controller.app_intercept as app_intercept_mod  # noqa: E402
from controller.app_intercept import AppIntercept  # noqa: E402
from diagnostics import control_events, control_lifecycle  # noqa: E402
from monitor.res_monitor import ResourceMonitor, _is_identifiable_representative  # noqa: E402
from balancer.balancer import (  # noqa: E402
    DynamicBalancer,
    LimitedApp,
    LimitRegistry,
    TopConsumerPrefetcher,
    _MonitorLoopState,
)
from controller.swap import MEM_RISE_TRIGGER  # noqa: E402

NOW = 1_000_000.0


class _Cfg:
    limit_policy = {'policy': 'separated', 'disk_io': {}}
    passive_resource_control = {'enabled': True}
    cgroup_mount = '/sys/fs/cgroup'
    cooldown_time = 60


class _MergeCfg:
    def __init__(self):
        self.controlled_apps = [{
            'id': 'existing.scope',
            'name': 'existing-app',
            'commandline': '/usr/bin/existing-app',
            'process_names': ['existing-app', 'shared-worker'],
            'bpf_name': ['existing-app'],
        }]
        self.writes = []

    def set_list_section(self, section, entries):
        self.writes.append((section, entries))
        self.controlled_apps = entries
        return True

    def remove_from_list_section(self, section, match):
        before = len(self.controlled_apps)
        self.controlled_apps = [e for e in self.controlled_apps
                                if any(e.get(k) != v for k, v in match.items())]
        removed = before - len(self.controlled_apps)
        if removed:
            self.writes.append((section, self.controlled_apps))
        return removed


class _Prefetcher:
    """Stand-in for TopConsumerPrefetcher: records how often it was resolved."""

    def __init__(self, apps, reach_threshold=True, stale=False):
        self.apps = apps
        self.reach_threshold = reach_threshold
        self._stale = stale
        self.resolved = 0
        self.started = []

    def resolve_for_critical(self, newer_than=None):
        self.resolved += 1
        return list(self.apps), self.reach_threshold

    def is_stale(self):
        return self._stale

    def cache_age(self):
        return float("inf")          # nothing cached: a climb is always worth a sample

    def start(self, reason, force=False):
        self.started.append(reason)


class _IoCtl:
    def __init__(self):
        self.set_calls = []
        self.restore_calls = []

    def get_disk_id(self, disk_filter=None):
        return {"nvme0n1": "259:0"}

    def set_disk_io_throttle(self, app_id, limits=None, disk_filter=None):
        self.set_calls.append((app_id, disk_filter))
        return True

    def restore_disk_io_throttle(self, app_id, disk_filter=None):
        self.restore_calls.append((app_id, disk_filter))
        return True


class _ControlManager:
    def __init__(self):
        self.adjust_calls = []
        # L2 is off in every test here: these tests are about which app gets
        # limited on which channel, and reclaim is a separate ladder rung with
        # its own suite (test_reclaim_ladder).  The attribute has to exist
        # though -- _tick_memory_reclaim reads it on every separated tick.
        self.reclaim_enabled = False
        self.sample_calls = 0
        # cgroupfs fallback for the auto memory cap. None means "could not read",
        # which is the honest default here: these tests hand the cap the RSS it
        # should use through the top-consumer sample instead.
        self.memory = types.SimpleNamespace(
            read_current=lambda cgroup: None,
            read_swap_current=lambda cgroup: None,
        )
        # Read on every tick by the early-prefetch check.  False plus a flat
        # window means "nothing is brewing", which is what these tests want:
        # they are about the disk channel, not about the memory warning path.
        self.is_memory_pre_oom = False
        self.swap = types.SimpleNamespace(enabled=False, mem_rise_rate=lambda: None)

    def adjust_resources(self, app_id, policy, **kwargs):
        self.adjust_calls.append((app_id, policy, kwargs))
        return True

    def set_limited_app_dominant(self, dominant, cgroups=None):
        pass

    def sample_memory(self):
        self.sample_calls += 1


def _candidate(app_id, pids=(111,)):
    """One top-consumer sample, in the shape both channels produce."""
    return {
        'app': {'id': app_id},
        'process': {'name': app_id.split('.')[0], 'pid': next(iter(pids), None)},
        'pids': list(pids),
        'extra_cgroups': [],
        'per_cgroup_mem_rss': {},
        'per_cgroup_cpu': {},
    }


def _balancer(sys_apps=None, disk_apps=None, disk_stale=False):
    b = DynamicBalancer.__new__(DynamicBalancer)  # no __init__: no BPF, no cgroups
    b.config = _Cfg()
    b.is_running = True
    b.io_ctl = _IoCtl()
    b.control_manager = _ControlManager()
    b.all_limits = LimitRegistry()
    b.top_prefetcher = _Prefetcher(sys_apps if sys_apps is not None else [_candidate('sys-app.scope')])
    b.disk_top_prefetcher = _Prefetcher(
        disk_apps if disk_apps is not None else [_candidate('hi-io.scope')], stale=disk_stale)
    b.resource_monitor = mock.Mock()
    b.resource_monitor.get_total_memory.return_value = 32000
    return b


def _state(**kwargs):
    state = _MonitorLoopState(default_idle_check_interval=10, idle_check_interval=10)
    state.current_time = NOW
    for key, value in kwargs.items():
        setattr(state, key, value)
    return state


def _limited(app_id, cpu_mem=False, io=False, name=None, public_id=None):
    return LimitedApp(
        public_app_id=public_id or app_id,
        app_name=name or app_id.split('.')[0],
        source="auto",
        limit_rates={'cpu_rate': 0.3, 'mem_rate': 0.1,
                     'disk_io_rate': {'read': 20, 'write': 10,
                                      'read_iops': 8000, 'write_iops': 1000}},
        limit_parts={'cpu_mem_limited': cpu_mem, 'io_limited': io},
        cgroups=[app_id],
        limit_disks=['nvme0n1'] if io else [],
        pids={111},
        limited_at=NOW,
    )


class CandidateBatchOwnershipTests(unittest.TestCase):
    """A held batch belongs to the channel and the episode that sampled it."""

    def _tick(self, b, state, pressure, disk_level):
        """Run one separated tick with the decision helpers stubbed out, so the
        assertions are about which candidates reach the apply step."""
        with mock.patch.object(b, '_update_dominant_flag_from_top'), \
                mock.patch.object(b, '_apply_resource_limits') as apply_mock, \
                mock.patch.object(b, '_target_still_present', return_value=True), \
                mock.patch.object(b, '_handle_critical_pressure',
                                  side_effect=lambda apps, reached: (
                                      True, False, apps[0]['app']['id'], {'cpu_rate': 0.3})), \
                mock.patch.object(b, '_handle_disk_io_stressed',
                                  side_effect=lambda apps: (
                                      True, False, apps[0]['app']['id'], {}, apps[0], 0)):
            b._tick_separated_policy(state, pressure, disk_level, True)
        return apply_mock

    def test_disk_batch_is_never_spent_on_a_sys_critical(self):
        """The field regression: candidates warmed for a disk-IO episode were still in
        the slot when CPU/memory went critical, so the sys path capped a disk-IO app
        (one that had since exited) instead of the process actually eating the CPU."""
        b = _balancer()
        state = _state(top_consume_apps=[_candidate('hi-io.scope')],
                       top_source='disk_io', top_fetched_at=NOW - 1, reach_threshold=True)

        apply_mock = self._tick(b, state, pressure="critical", disk_level="low")

        self.assertEqual(b.top_prefetcher.resolved, 1, "sys channel must sample its own batch")
        self.assertEqual(apply_mock.call_args.args[1], 'sys-app.scope')

    def test_sys_batch_is_never_spent_on_a_disk_critical(self):
        """The mirror image: the sys ranking is by CPU/memory, so its #1 need not be
        doing any IO at all."""
        b = _balancer()
        state = _state(top_consume_apps=[_candidate('sys-app.scope')],
                       top_source='sys', top_fetched_at=NOW - 1, reach_threshold=False)

        apply_mock = self._tick(b, state, pressure="high", disk_level="critical")

        self.assertEqual(b.disk_top_prefetcher.resolved, 1)
        self.assertEqual(apply_mock.call_args.args[1], 'hi-io.scope')

    def test_batch_older_than_the_ttl_is_resampled(self):
        """Same channel, but the pressure that justified the batch is long gone."""
        b = _balancer()
        state = _state(top_consume_apps=[_candidate('stale-app.scope')],
                       top_source='sys', reach_threshold=True,
                       top_fetched_at=NOW - _MonitorLoopState.TOP_BATCH_TTL - 1)

        apply_mock = self._tick(b, state, pressure="critical", disk_level="low")

        self.assertEqual(apply_mock.call_args.args[1], 'sys-app.scope')

    def test_fresh_batch_of_the_same_channel_is_reused(self):
        """The batch is held on purpose -- resampling is a multi-second pipeline."""
        b = _balancer()
        state = _state(top_consume_apps=[_candidate('sys-app.scope'), _candidate('second.scope')],
                       top_source='sys', top_fetched_at=NOW - 1, reach_threshold=True)

        self._tick(b, state, pressure="critical", disk_level="low")

        self.assertEqual(b.top_prefetcher.resolved, 0, "must not resample a fresh batch")

    def test_disk_high_holds_its_batch_within_the_episode(self):
        """At "high" nothing is throttled; the batch is kept for the critical tick it
        was warmed for."""
        b = _balancer()
        state = _state()

        self._tick(b, state, pressure="high", disk_level="high")

        self.assertEqual([c['app']['id'] for c in state.top_consume_apps], ['hi-io.scope'])
        self.assertEqual(state.top_source, 'disk_io')

    def test_held_disk_batch_is_dropped_when_the_stress_ends(self):
        """Once the disk calms down the held batch describes an episode that is over."""
        b = _balancer()
        state = _state(top_consume_apps=[_candidate('hi-io.scope')],
                       top_source='disk_io', top_fetched_at=NOW - 1, reach_threshold=True,
                       disk_high_since=NOW - 60)

        b._maybe_trigger_prefetch(state, pressure="low", disk_level="low", passive_enabled=True)

        self.assertEqual(state.top_consume_apps, [])
        self.assertIsNone(state.top_source)
        self.assertFalse(state.reach_threshold)

    def test_reach_threshold_does_not_survive_a_dropped_batch(self):
        """The disk channel pins reach_threshold to True; leaking that into the sys
        channel is what let a below-threshold sample be limited anyway."""
        state = _state(top_consume_apps=[_candidate('hi-io.scope')],
                       top_source='disk_io', top_fetched_at=NOW, reach_threshold=True)

        self.assertIsNotNone(state.stale_top_batch_reason('sys', NOW))
        state.drop_top_batch()
        self.assertFalse(state.reach_threshold)

    def test_system_critical_adds_cpu_mem_limit_to_io_limited_target(self):
        """An I/O-only cap must not block CPU/mem protection for the same cgroup."""
        b = _balancer()
        b.all_limits.apps['sys-app.scope'] = _limited('sys-app.scope', io=True)
        state = _state()

        with mock.patch.object(b, '_apply_resource_limits') as apply_mock, \
                mock.patch.object(b, '_target_still_present', return_value=True), \
                mock.patch.object(b, '_handle_critical_pressure',
                                  return_value=(True, False, 'sys-app.scope', {'cpu_rate': 0.3})):
            b._tick_separated_policy(state, 'critical', 'low', True)

        apply_mock.assert_called_once()
        self.assertFalse(apply_mock.call_args.kwargs['is_disk_io_stressed'])

    def test_system_critical_does_not_repeat_existing_cpu_mem_limit(self):
        """The system channel still skips a cgroup that already has its own CPU/mem cap."""
        b = _balancer()
        b.all_limits.apps['sys-app.scope'] = _limited('sys-app.scope', cpu_mem=True)
        state = _state()

        with mock.patch.object(b, '_apply_resource_limits') as apply_mock, \
                mock.patch.object(b, '_target_still_present', return_value=True), \
                mock.patch.object(b, '_handle_critical_pressure',
                                  return_value=(True, False, 'sys-app.scope', {'cpu_rate': 0.3})):
            b._tick_separated_policy(state, 'critical', 'low', True)

        apply_mock.assert_not_called()

    def test_system_critical_is_not_blocked_by_disk_high(self):
        """Disk high only holds an IO candidate; system critical still limits memory/CPU."""
        b = _balancer()
        state = _state()

        with mock.patch.object(b, '_apply_resource_limits') as apply_mock, \
                mock.patch.object(b, '_target_still_present', return_value=True), \
                mock.patch.object(b, '_handle_critical_pressure',
                                  return_value=(True, False, 'sys-app.scope', {'cpu_rate': 0.3})):
            b._tick_separated_policy(state, 'critical', 'high', True)

        apply_mock.assert_called_once()
        self.assertFalse(apply_mock.call_args.kwargs['is_disk_io_stressed'])
        self.assertEqual(b.disk_top_prefetcher.resolved, 0)

    def test_disk_critical_does_not_get_to_apply_while_the_system_is_critical(self):
        """Both channels critical at once: only the system channel acts. Writing an
        io.max here would cap the very app the system channel is about to make a
        reclaim target, which is the conflict _clear_io_cap_before_sys_limit exists
        to undo -- cheaper never to create it. The disk stays critical, so the next
        tick after memory calms down throttles it then."""
        b = _balancer()
        state = _state()

        with mock.patch.object(b, '_apply_resource_limits') as apply_mock, \
                mock.patch.object(b, '_target_still_present', return_value=True), \
                mock.patch.object(b, '_handle_disk_io_stressed') as disk_pick, \
                mock.patch.object(b, '_handle_critical_pressure',
                                  return_value=(True, False, 'sys-app.scope', {'cpu_rate': 0.3})):
            b._tick_separated_policy(state, 'critical', 'critical', True)

        apply_mock.assert_called_once()
        self.assertFalse(apply_mock.call_args.kwargs['is_disk_io_stressed'])
        # The disk arm is not merely out-voted on the apply -- it never runs, so it
        # neither samples nor spends a candidate batch on this tick.
        disk_pick.assert_not_called()
        self.assertEqual(b.disk_top_prefetcher.resolved, 0)

    def test_disk_critical_applies_once_the_system_is_no_longer_critical(self):
        """The other half of the hand-off: yielding is deferral, not forgiveness."""
        b = _balancer()
        state = _state()

        with mock.patch.object(b, '_apply_resource_limits') as apply_mock, \
                mock.patch.object(b, '_target_still_present', return_value=True), \
                mock.patch.object(b, '_handle_disk_io_stressed',
                                  return_value=(True, False, 'hi-io.scope',
                                                {'disk_io_rate': {'read': 20}},
                                                _candidate('hi-io.scope'), 0)):
            b._tick_separated_policy(state, 'high', 'critical', True)

        apply_mock.assert_called_once()
        self.assertTrue(apply_mock.call_args.kwargs['is_disk_io_stressed'])

    def test_unmanaged_system_candidate_uses_sampled_cgroup_for_restoration(self):
        """A bare process name must not be retained as the cgroup restore target."""
        b = _balancer()
        b.resource_monitor.get_resource_usage.return_value = {
            'cpu': {'is_busy': False},
            'memory': {'is_busy': False},
        }
        candidate = _candidate('optimum-cli')
        candidate['cgroup'] = '/sys/fs/cgroup/user.slice/user-1000.slice/session-6215.scope'

        with mock.patch.object(balancer_mod.app_utils, 'get_app_control_info',
                               return_value=(False, None)):
            should_adjust, is_controlled, target_id, _ = b._handle_critical_pressure(
                [candidate], True)

        self.assertTrue(should_adjust)
        self.assertFalse(is_controlled)
        self.assertEqual(target_id, 'session-6215.scope')
        self.assertEqual(candidate['public_app_id'], 'optimum-cli')


class EarlyPrefetchTests(unittest.TestCase):
    """Warming the memory cache before the pressure *level* moves.

    On the incident run the level went low -> critical in a single refresh, so
    the "entering_high" edge never fired once and the first critical tick paid
    a 6.45 s synchronous fetch while the OOM killer was already running.  Two
    signals catch that climb earlier: the pre-OOM band (70% used, true 10 s
    before the level moved) and the memory slope (true 15 s before).
    """

    def _b(self, pre_oom=False, rise=None):
        b = _balancer()
        b.control_manager.is_memory_pre_oom = pre_oom
        b.control_manager.swap = types.SimpleNamespace(
            enabled=False, mem_rise_rate=lambda: rise)
        return b

    def _tick(self, b, state, pressure="low"):
        # The pre-OOM-band and slope arms run on every loop pass (not inside the
        # idle_check gate that _maybe_trigger_prefetch sits behind), so that is what is driven here.
        b._maybe_prefetch_early(state)
        return b.top_prefetcher.started

    def test_entering_the_band_warms_the_cache_while_the_level_says_low(self):
        b = self._b(pre_oom=True)
        started = self._tick(b, _state())
        self.assertEqual(started, ["entering_pre_oom"])
        # And specifically *not* via the edge that never fires in practice.
        self.assertNotIn("entering_high", started)

    def test_sitting_in_the_band_does_not_resample(self):
        """Edge-triggered: a NAS that simply runs warm must not resample every
        tick.  Only the crossing is news."""
        b = self._b(pre_oom=True)
        state = _state()
        self._tick(b, state)
        self._tick(b, state)
        self.assertEqual(b.top_prefetcher.started, ["entering_pre_oom"])

    def test_leaving_and_re_entering_the_band_warms_again(self):
        b = self._b(pre_oom=True)
        state = _state()
        self._tick(b, state)
        b.control_manager.is_memory_pre_oom = False
        self._tick(b, state)
        b.control_manager.is_memory_pre_oom = True
        self._tick(b, state)
        self.assertEqual(b.top_prefetcher.started,
                         ["entering_pre_oom", "entering_pre_oom"])

    def test_a_fast_climb_warms_the_cache_below_the_band(self):
        """The backstop for the worst case: the band leaves ~10 s of lead and a
        contended fetch was measured at 9.44 s.  16% -> 55% in five seconds is
        39 points, well past the trigger, and that happened 15 s earlier."""
        b = self._b(pre_oom=False, rise=0.39)
        self.assertEqual(self._tick(b, _state()), ["memory_climbing"])

    def test_the_trigger_is_the_configured_threshold(self):
        b = self._b(pre_oom=False, rise=MEM_RISE_TRIGGER)
        self.assertEqual(self._tick(b, _state()), ["memory_climbing"])
        b = self._b(pre_oom=False, rise=MEM_RISE_TRIGGER - 0.01)
        self.assertEqual(self._tick(b, _state()), [])

    def test_memory_being_released_is_not_a_trigger(self):
        b = self._b(pre_oom=False, rise=-0.30)
        self.assertEqual(self._tick(b, _state()), [])

    def test_too_little_history_is_not_a_trigger(self):
        """mem_rise_rate() returns None on a cold start; nobody prefetches
        because the process has only just come up."""
        b = self._b(pre_oom=False, rise=None)
        self.assertEqual(self._tick(b, _state()), [])

    def test_the_band_wins_over_the_slope(self):
        """Both true at once is one fetch, not two -- the band edge returns."""
        b = self._b(pre_oom=True, rise=0.39)
        self.assertEqual(self._tick(b, _state()), ["entering_pre_oom"])

    def test_passive_control_off_suppresses_both(self):
        """Nothing consumes the sampling when passive control is off, so paying
        several seconds for it is pure waste."""
        b = self._b(pre_oom=True, rise=0.39)
        b._maybe_trigger_prefetch(_state(), pressure="low", disk_level="low",
                                  passive_enabled=False)
        self.assertEqual(b.top_prefetcher.started, [])


class CriticalResolveCacheTests(unittest.TestCase):
    """What counts as "the cache has an answer".

    The bug: validity was tested as ``if apps:``, so "a fetch completed and
    found nobody above the threshold" -- the normal state of an idle machine --
    was indistinguishable from "no fetch has ever run".  Every critical event
    on such a box therefore paid the full multi-second blocking fetch to be
    told ``[]`` again, on the one code path where seconds cost the most.
    """

    def _settle(self, prefetcher, timeout=2.0):
        deadline = time.time() + timeout
        while prefetcher._inflight.is_set() and time.time() < deadline:
            time.sleep(0.005)
        self.assertFalse(prefetcher._inflight.is_set(), "prefetch never finished")

    def test_a_completed_empty_fetch_is_an_answer_not_a_cold_start(self):
        calls = []

        def fetch():
            calls.append(1)
            return [], False

        p = TopConsumerPrefetcher(fetch)
        p.start("warm")
        self._settle(p)
        self.assertEqual(len(calls), 1)

        apps, threshold = p.resolve_for_critical()
        self.assertEqual(apps, [])
        self.assertFalse(threshold)
        self.assertEqual(len(calls), 1, "must not resample to be told [] again")

    def test_a_real_cold_start_still_falls_back_to_a_blocking_fetch(self):
        """The fallback has to survive: the first critical event after boot
        must not proceed with no idea who is eating the machine."""
        calls = []

        def fetch():
            calls.append(1)
            return [_candidate('sys-app.scope')], True

        apps, threshold = TopConsumerPrefetcher(fetch).resolve_for_critical()
        self.assertEqual(len(calls), 1)
        self.assertEqual([c['app']['id'] for c in apps], ['sys-app.scope'])
        self.assertTrue(threshold)

    def test_a_stale_empty_cache_is_returned_now_and_refreshed_behind(self):
        """Same rule past MAX_CACHE_AGE: answer from the cache immediately,
        resample in the background.  Blocking is never the right trade here."""
        calls = []

        def fetch():
            calls.append(1)
            return [], False

        p = TopConsumerPrefetcher(fetch)
        p.start("warm")
        self._settle(p)
        with p._lock:
            p._cache["fetched_at"] = time.time() - p.MAX_CACHE_AGE - 1

        apps, _ = p.resolve_for_critical()
        self.assertEqual(apps, [])
        self._settle(p)
        self.assertEqual(len(calls), 2, "background refresh should have run")


class TooOldCacheTests(unittest.TestCase):
    """A list minutes old is not acted on: it names apps, pids and ranks that have moved on."""

    def test_a_list_past_the_usable_age_is_resampled_not_used(self):
        calls = []

        def fetch():
            calls.append(1)
            return [_candidate('fresh.scope')], True

        p = TopConsumerPrefetcher(fetch)
        with p._lock:
            p._cache.update(apps=[_candidate('old.scope')], reach_threshold=True,
                            fetched_at=time.time() - p.MAX_USABLE_AGE - 5)
        apps, _ = p.resolve_for_critical()
        self.assertEqual([c['app']['id'] for c in apps], ['fresh.scope'])
        self.assertEqual(len(calls), 1)
        self.assertLess(p.cache_age(), 5)                  # and the answer is kept for the next call

    def test_a_list_between_stale_and_unusable_is_still_returned_now(self):
        calls = []

        def fetch():
            calls.append(1)
            return [_candidate('fresh.scope')], True

        p = TopConsumerPrefetcher(fetch)
        with p._lock:
            p._cache.update(apps=[_candidate('old.scope')], reach_threshold=True,
                            fetched_at=time.time() - p.MAX_CACHE_AGE - 10)
        apps, _ = p.resolve_for_critical()
        self.assertEqual([c['app']['id'] for c in apps], ['old.scope'])      # no blocking

    def test_cache_age_is_infinite_before_any_fetch(self):
        self.assertEqual(TopConsumerPrefetcher(lambda: ([], False)).cache_age(), float("inf"))


class InflightWaitTests(unittest.TestCase):
    """Waiting for a fetch that is already running -- instead of racing it with a second one."""

    def _slow(self, seconds, apps):
        calls = []

        def fetch():
            calls.append(time.time())
            time.sleep(seconds)
            return apps, True
        return fetch, calls

    def test_a_cold_critical_waits_for_the_running_prefetch_instead_of_sampling_again(self):
        """Event.wait() on the in-flight flag returned at once (it is set *while* a fetch runs),
        so this used to log 'waited 0.00s' and start a duplicate multi-second sample."""
        fetch, calls = self._slow(0.4, [_candidate('hog.scope')])
        p = TopConsumerPrefetcher(fetch)
        p.start("warm")
        started = time.time()
        apps, _ = p.resolve_for_critical()
        self.assertEqual([c['app']['id'] for c in apps], ['hog.scope'])
        self.assertEqual(len(calls), 1, "must not start a second fetch")
        self.assertGreaterEqual(time.time() - started, 0.3)

    def test_a_requested_fresh_sample_is_waited_for(self):
        fetch, calls = self._slow(0.4, [_candidate('new.scope')])
        p = TopConsumerPrefetcher(fetch)
        with p._lock:
            p._cache.update(apps=[_candidate('old.scope')], reach_threshold=True,
                            fetched_at=time.time() - 5)
        asked_at = time.time()
        p.start("no_candidate", force=True)
        apps, _ = p.resolve_for_critical(newer_than=asked_at)
        self.assertEqual([c['app']['id'] for c in apps], ['new.scope'])
        self.assertEqual(len(calls), 1)

    def test_without_a_fetch_running_the_old_list_is_returned_at_once(self):
        fetch, calls = self._slow(0.4, [_candidate('new.scope')])
        p = TopConsumerPrefetcher(fetch)
        with p._lock:
            p._cache.update(apps=[_candidate('old.scope')], reach_threshold=True,
                            fetched_at=time.time() - 5)
        started = time.time()
        apps, _ = p.resolve_for_critical(newer_than=time.time())
        self.assertEqual([c['app']['id'] for c in apps], ['old.scope'])
        self.assertLess(time.time() - started, 0.2)
        self.assertEqual(calls, [])

    def test_force_skips_the_debounce_but_not_the_in_flight_check(self):
        fetch, calls = self._slow(0.3, [_candidate('x.scope')])
        p = TopConsumerPrefetcher(fetch)
        self.assertTrue(p.start("first"))
        self.assertFalse(p.start("second", force=True), "a fetch is already running")
        p._wait_inflight(2.0)
        self.assertFalse(p.start("third"), "cache is fresh: debounced")
        self.assertTrue(p.start("fourth", force=True), "forced past the debounce")
        p._wait_inflight(2.0)


class DiskPrefetchPriorityTests(unittest.TestCase):
    """Memory outranks disk when both channels are loaded.

    Asymmetric costs: the memory fetch stretches from 1.17 s to 9.44 s under
    CPU contention and has an OOM kill at the end of it, while disk pressure
    has no equivalent cliff -- the worst case there is a few seconds of slow.
    """

    def _b(self):
        b = _balancer()
        b.control_manager.is_memory_pre_oom = False
        b.control_manager.swap = types.SimpleNamespace(
            enabled=False, mem_rise_rate=lambda: None)
        return b

    def test_the_disk_edge_is_deferred_while_memory_is_critical(self):
        b = self._b()
        b._maybe_trigger_prefetch(_state(prev_disk_level="low"),
                                  pressure="critical", disk_level="high",
                                  passive_enabled=True)
        self.assertEqual(b.disk_top_prefetcher.started, [])

    def test_the_disk_edge_fires_normally_when_memory_is_merely_high(self):
        b = self._b()
        b._maybe_trigger_prefetch(_state(prev_disk_level="low"),
                                  pressure="high", disk_level="high",
                                  passive_enabled=True)
        self.assertEqual(b.disk_top_prefetcher.started, ["entering_disk_high"])

    def test_the_episode_timer_keeps_running_while_deferred(self):
        """The deferral gates the fetch only.  Clearing disk_high_since here
        would tell the channel the episode ended, and it would drop a batch it
        is still holding."""
        b = self._b()
        state = _state(prev_disk_level="low",
                       top_consume_apps=[_candidate('hi-io.scope')],
                       top_source='disk_io', top_fetched_at=NOW - 1)
        b._maybe_trigger_prefetch(state, pressure="critical", disk_level="high",
                                  passive_enabled=True)
        self.assertEqual(state.disk_high_since, NOW)
        self.assertEqual([c['app']['id'] for c in state.top_consume_apps],
                         ['hi-io.scope'])

    def test_a_deferred_sustained_recheck_retries_on_the_next_calm_tick(self):
        """The timer is deliberately left alone when the recheck is skipped, so
        it happens as soon as memory is out of the way rather than waiting
        another full SUSTAINED_CRITICAL_REFRESH_SEC."""
        b = self._b()
        due = NOW - TopConsumerPrefetcher.SUSTAINED_CRITICAL_REFRESH_SEC - 1
        state = _state(prev_disk_level="high", disk_high_since=due,
                       disk_last_recheck_time=due)
        b._maybe_trigger_prefetch(state, pressure="critical", disk_level="high",
                                  passive_enabled=True)
        self.assertEqual(b.disk_top_prefetcher.started, [])
        self.assertEqual(state.disk_last_recheck_time, due, "timer must not advance")

        state.current_time = NOW + 1
        b._maybe_trigger_prefetch(state, pressure="high", disk_level="high",
                                  passive_enabled=True)
        self.assertEqual(b.disk_top_prefetcher.started, ["sustained_disk_recheck"])
        self.assertEqual(state.disk_last_recheck_time, NOW + 1)

    def test_a_disk_only_stress_is_untouched_by_any_of_this(self):
        """The common case has to be byte-for-byte what it was: memory calm,
        disk climbing, both the edge and the sustained recheck fire."""
        b = self._b()
        due = NOW - TopConsumerPrefetcher.SUSTAINED_CRITICAL_REFRESH_SEC - 1
        state = _state(prev_disk_level="low")
        b._maybe_trigger_prefetch(state, pressure="low", disk_level="critical",
                                  passive_enabled=True)
        state.prev_disk_level = "critical"
        state.disk_last_recheck_time = due
        b._maybe_trigger_prefetch(state, pressure="low", disk_level="critical",
                                  passive_enabled=True)
        self.assertEqual(b.disk_top_prefetcher.started,
                         ["entering_disk_high", "sustained_disk_recheck"])


class AutoLimitRestoreFailureTests(unittest.TestCase):
    """A failed auto-limit restore must remain retryable."""

    def test_failed_restore_keeps_auto_limit_registered(self):
        b = _balancer()
        entry = _limited('session-8740.scope', cpu_mem=True)
        b.all_limits.apps['session-8740.scope'] = entry

        with mock.patch.object(b, '_restore_entry', return_value=False):
            ok, message = b.restore_auto_limited('session-8740.scope')

        self.assertFalse(ok)
        self.assertEqual(message, 'Failed to restore resources for this app')
        self.assertIs(b.all_limits.apps['session-8740.scope'], entry)
        self.assertEqual(b.all_limits.list_exclusions(), [])


class GoneTargetTests(unittest.TestCase):
    """A candidate is a snapshot; the app may have exited before we act on it."""

    def test_dead_target_is_not_limited(self):
        b = _balancer()
        state = _state()
        with mock.patch.object(b, '_update_dominant_flag_from_top'), \
                mock.patch.object(b, '_apply_resource_limits') as apply_mock, \
                mock.patch.object(b, '_pid_gone_or_dying', return_value=True), \
                mock.patch.object(b, '_cgroup_exists', return_value=False), \
                mock.patch.object(b, '_handle_critical_pressure',
                                  return_value=(True, False, 'sys-app.scope', {'cpu_rate': 0.3})):
            b._tick_separated_policy(state, "critical", "low", True)
        apply_mock.assert_not_called()

    def test_a_live_pid_is_enough(self):
        b = _balancer()
        with mock.patch.object(b, '_pid_gone_or_dying', return_value=False):
            self.assertTrue(b._target_still_present(_candidate('x.scope'), 'x.scope'))

    def test_surviving_cgroup_covers_a_churned_pid_snapshot(self):
        """A long-lived scope whose sampled workers have exited is still limitable."""
        b = _balancer()
        with mock.patch.object(b, '_pid_gone_or_dying', return_value=True), \
                mock.patch.object(b, '_cgroup_exists', return_value=True):
            self.assertTrue(b._target_still_present(_candidate('x.scope'), 'x.scope'))

    def test_reaper_records_recovery_when_a_manual_limited_app_exits(self):
        b = _balancer()
        entry = _limited('exited.scope', cpu_mem=True, io=True, public_id='app-1')
        entry.source = 'manual'
        entry.protection_id = 'protect-1'
        b.all_limits.apps['exited.scope'] = entry

        with mock.patch.object(b, '_pid_gone_or_dying', return_value=True), \
                mock.patch.object(b, '_cgroup_exists', return_value=False), \
                mock.patch.object(balancer_mod, '_emit_control_events') as emit, \
                mock.patch.object(balancer_mod.app_utils, 'check_app_running_status', return_value='stopped'), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils.callback_manager, 'send_callback_notification'):
            b._reap_closed_apps()

        self.assertNotIn('exited.scope', b.all_limits.apps)
        recovered = [call for call in emit.call_args_list if call.args[0] == 'RECOVERED']
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0].kwargs['protection_id'], 'protect-1')
        self.assertEqual(
            recovered[0].args[1],
            {'cpu_mem_limited': True, 'io_limited': True},
        )

    def test_reaper_restores_auto_handoff_without_pid_snapshot_when_app_is_stopped(self):
        b = _balancer()
        entry = _limited('optimum.scope', cpu_mem=True, public_id='optimum-app')
        entry.source = 'manual'
        entry.adopted_from_auto = True
        entry.pids = set()
        b.all_limits.apps['optimum.scope'] = entry

        with mock.patch.object(b, '_cgroup_exists', return_value=False), \
                mock.patch.object(balancer_mod.app_utils, 'check_app_running_status', return_value='stopped'), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils.callback_manager, 'send_callback_notification'):
            b._reap_closed_apps()

        self.assertNotIn('optimum.scope', b.all_limits.apps)

    def test_reaper_keeps_no_pid_limit_when_app_still_runs(self):
        b = _balancer()
        entry = _limited('active.scope', cpu_mem=True, public_id='active-app')
        entry.source = 'manual'
        entry.pids = set()
        b.all_limits.apps['active.scope'] = entry

        with mock.patch.object(balancer_mod.app_utils, 'check_app_running_status', return_value='running'):
            b._reap_closed_apps()

        self.assertIn('active.scope', b.all_limits.apps)

    def test_reaper_restores_auto_discovery_when_representative_exits_in_shared_scope(self):
        b = _balancer()
        entry = _limited('session-7782.scope', io=True, public_id='session-7782.scope')
        entry.source = 'auto'
        entry.app_name = 'optimum-cli'
        entry.pids = {2007693, 1974386}
        entry.representative_pid = 2007693
        b.all_limits.apps['session-7782.scope'] = entry

        def gone(pid):
            return pid == 2007693

        with mock.patch.object(b, '_pid_gone_or_dying', side_effect=gone), \
                mock.patch.object(balancer_mod.app_utils, 'check_app_running_status', return_value='stopped'), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils.callback_manager, 'send_callback_notification'):
            b._reap_closed_apps()

        self.assertNotIn('session-7782.scope', b.all_limits.apps)

    def test_reaper_keeps_shared_scope_limit_when_representative_app_still_runs(self):
        b = _balancer()
        entry = _limited('session-7782.scope', io=True, public_id='session-7782.scope')
        entry.source = 'auto'
        entry.app_name = 'optimum-cli'
        entry.pids = {2007693, 1974386}
        entry.representative_pid = 2007693
        b.all_limits.apps['session-7782.scope'] = entry

        def gone(pid):
            return pid == 2007693

        with mock.patch.object(b, '_pid_gone_or_dying', side_effect=gone), \
                mock.patch.object(balancer_mod.app_utils, 'check_app_running_status', return_value='running'):
            b._reap_closed_apps()

        self.assertIn('session-7782.scope', b.all_limits.apps)


class AutoToManualScopeTests(unittest.TestCase):
    """Taking control must retain exactly the cgroups Auto Control limited."""

    def test_manual_limit_reclaims_successful_cgroup_to_its_memory_high(self):
        b = _balancer()
        usage = {
            'cgroup_paths': ['/user.slice/user-1000.slice/app-test.scope'],
            'pids': [111],
            'cpu_percent': 100,
            'mem_current': 1000,
            'mem_swap_current': 0,
            'per_cgroup_mem': {'app-test.scope': 1000},
            'per_cgroup_cpu_delta': {'app-test.scope': 100},
            'io_read_mb': 0,
            'io_write_mb': 0,
            'io_read_iops': 0,
            'io_write_iops': 0,
        }
        b.control_manager.adjust_resources = mock.Mock(return_value=True)
        b.control_manager.reclaim_memory_to_target = mock.Mock(
            return_value=types.SimpleNamespace(
                reclaimed_bytes=100 * 1024 * 1024, elapsed_ms=100,
                ok=True, reason="target reached",
            )
        )
        b.get_limited_rates = mock.Mock(return_value={
            'cpu_rate': 0.3,
            'mem_rate': 0.5,
            'disk_io_rate': {},
        })

        with mock.patch.object(balancer_mod.app_utils, 'get_app_resource_usage', return_value=usage), \
                mock.patch.object(balancer_mod.app_utils, 'get_cgroup_path_by_pid',
                                  return_value=usage['cgroup_paths'][0]), \
                mock.patch.object(b, '_is_io_limit_reached', return_value=False), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils.callback_manager,
                                  'send_callback_notification'), \
                mock.patch.object(balancer_mod, '_emit_control_events'):
            result = b.set_resource_limit('test-app', 'test app', 'low')

        self.assertTrue(result)
        (cgroup, target), kwargs = b.control_manager.reclaim_memory_to_target.call_args
        self.assertEqual((cgroup, target), ('app-test.scope', 500 * 1024 * 1024))
        # The growth gate must be the balancer's own rate limiter, or a manual
        # limit can allocate a swapfile a periodic L0 check just allocated.
        b._last_swap_growth_at = 0.0
        b._swap_growth_lock = threading.Lock()
        self.assertTrue(kwargs['growth_gate']())
        self.assertFalse(kwargs['growth_gate']())
        entry = b.all_limits.apps['app-test.scope']
        self.assertEqual(entry.source, 'manual')

    def test_manual_limit_reclaims_with_the_operation_lock_released(self):
        """A reclaim blocking for seconds must not stall the pressure loop."""
        b = _balancer()
        usage = {
            'cgroup_paths': ['/user.slice/user-1000.slice/app-test.scope'],
            'pids': [111],
            'cpu_percent': 100,
            'mem_current': 1000,
            'mem_swap_current': 0,
            'per_cgroup_mem': {'app-test.scope': 1000},
            'per_cgroup_cpu_delta': {'app-test.scope': 100},
            'io_read_mb': 0,
            'io_write_mb': 0,
            'io_read_iops': 0,
            'io_write_iops': 0,
        }
        b.control_manager.adjust_resources = mock.Mock(return_value=True)
        held_during_reclaim = []

        def lock_is_held():
            # acquire(blocking=False) on this thread would succeed on an RLock we
            # already own, so a second thread has to do the asking -- and the same
            # thread must release it, or RLock raises on the foreign release.
            probe = []

            def attempt():
                acquired = b.all_limits.operation_lock.acquire(blocking=False)
                probe.append(acquired)
                if acquired:
                    b.all_limits.operation_lock.release()

            thread = threading.Thread(target=attempt)
            thread.start()
            thread.join()
            return not (probe and probe[0])

        def observe(cgroup, target, growth_gate=None):
            held_during_reclaim.append(lock_is_held())
            return types.SimpleNamespace(
                reclaimed_bytes=0, elapsed_ms=0, ok=True, reason="noop")

        b.control_manager.reclaim_memory_to_target = mock.Mock(side_effect=observe)
        b.get_limited_rates = mock.Mock(return_value={
            'cpu_rate': 0.3, 'mem_rate': 0.5, 'disk_io_rate': {},
        })

        with mock.patch.object(balancer_mod.app_utils, 'get_app_resource_usage', return_value=usage), \
                mock.patch.object(balancer_mod.app_utils, 'get_cgroup_path_by_pid',
                                  return_value=usage['cgroup_paths'][0]), \
                mock.patch.object(b, '_is_io_limit_reached', return_value=False), \
                mock.patch.object(b, '_claim_swap_growth_slot', return_value=False), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils.callback_manager,
                                  'send_callback_notification'), \
                mock.patch.object(balancer_mod, '_emit_control_events'):
            b.set_resource_limit('test-app', 'test app', 'low')

        self.assertEqual(held_during_reclaim, [False])

    def test_manual_limit_skips_reclaim_when_no_memory_cap_was_applied(self):
        b = _balancer()
        usage = {
            'cgroup_paths': ['/user.slice/user-1000.slice/app-test.scope'],
            'pids': [111],
            'cpu_percent': 100,
            'mem_current': 1000,
            'mem_swap_current': 0,
            'per_cgroup_mem': {'app-test.scope': 1000},
            'per_cgroup_cpu_delta': {'app-test.scope': 100},
            'io_read_mb': 0,
            'io_write_mb': 0,
            'io_read_iops': 0,
            'io_write_iops': 0,
        }
        b.control_manager.adjust_resources = mock.Mock(return_value=True)
        b.control_manager.reclaim_memory_to_target = mock.Mock()
        b.get_limited_rates = mock.Mock(return_value={
            'cpu_rate': 0.3, 'mem_rate': None, 'disk_io_rate': {},
        })

        with mock.patch.object(balancer_mod.app_utils, 'get_app_resource_usage', return_value=usage), \
                mock.patch.object(balancer_mod.app_utils, 'get_cgroup_path_by_pid',
                                  return_value=usage['cgroup_paths'][0]), \
                mock.patch.object(b, '_is_io_limit_reached', return_value=False), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils.callback_manager,
                                  'send_callback_notification'), \
                mock.patch.object(balancer_mod, '_emit_control_events'):
            self.assertTrue(b.set_resource_limit('test-app', 'test app', 'low'))

        b.control_manager.reclaim_memory_to_target.assert_not_called()

    def _io_and_mem_usage(self):
        return {
            'cgroup_paths': ['/user.slice/user-1000.slice/app-test.scope'],
            'pids': [111],
            'cpu_percent': 100,
            'mem_current': 1000,
            'mem_swap_current': 0,
            'per_cgroup_mem': {'app-test.scope': 1000},
            'per_cgroup_cpu_delta': {'app-test.scope': 100},
            'io_read_mb': 0, 'io_write_mb': 0,
            'io_read_iops': 0, 'io_write_iops': 0,
        }

    def _run_manual_limit_with_io(self, b, order, mem_rate=0.5):
        """One manual limit asking for a memory cap and a disk-IO cap at once."""
        usage = self._io_and_mem_usage()
        b.control_manager.adjust_resources = mock.Mock(return_value=True)
        b.control_manager.reclaim_memory_to_target = mock.Mock(
            side_effect=lambda *a, **k: order.append('reclaim') or types.SimpleNamespace(
                reclaimed_bytes=0, elapsed_ms=0, ok=True, reason="noop"))
        b.io_ctl.set_disk_io_throttle = mock.Mock(
            side_effect=lambda *a, **k: order.append('io.max') or True)
        b.get_limited_rates = mock.Mock(return_value={
            'cpu_rate': 0.3, 'mem_rate': mem_rate,
            'disk_io_rate': {'read': 10, 'write': 10,
                             'read_iops': 2000, 'write_iops': 2000},
        })
        with mock.patch.object(balancer_mod.app_utils, 'get_app_resource_usage', return_value=usage), \
                mock.patch.object(balancer_mod.app_utils, 'get_cgroup_path_by_pid',
                                  return_value=usage['cgroup_paths'][0]), \
                mock.patch.object(b, '_is_io_limit_reached', return_value=True), \
                mock.patch.object(b, '_claim_swap_growth_slot', return_value=False), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils.callback_manager,
                                  'send_callback_notification'), \
                mock.patch.object(balancer_mod, '_emit_control_events'):
            return b.set_resource_limit('test-app', 'test app', 'low')

    def test_the_io_cap_goes_on_after_the_reclaim_not_before(self):
        """Reclaim writes the app's anon pages to swap, and swap bios carry the
        owning memcg's blkcg -- so an io.max installed first throttles the very
        reclaim the memory cap asked for.  Measured: a 5.3 GB reclaim took 7.6 s
        unthrottled and would need ~9 minutes behind a 10 MB/s cap."""
        b = _balancer()
        order = []
        self.assertTrue(self._run_manual_limit_with_io(b, order))
        self.assertEqual(order[0], 'reclaim')
        self.assertIn('io.max', order)
        self.assertLess(order.index('reclaim'), order.index('io.max'))

    def test_a_deferred_io_cap_is_recorded_once_it_actually_lands(self):
        """The entry is created before the cap exists, so io_limited starts
        False and only becomes True after the deferred write succeeds -- a limit
        the registry claims must always have a restore to pair with."""
        b = _balancer()
        self._run_manual_limit_with_io(b, [])
        self.assertTrue(b.all_limits.apps['app-test.scope'].limit_parts['io_limited'])

    def test_a_failed_deferred_io_cap_is_not_claimed_as_applied(self):
        b = _balancer()
        usage = self._io_and_mem_usage()
        b.control_manager.adjust_resources = mock.Mock(return_value=True)
        b.control_manager.reclaim_memory_to_target = mock.Mock(
            return_value=types.SimpleNamespace(
                reclaimed_bytes=0, elapsed_ms=0, ok=True, reason="noop"))
        b.io_ctl.set_disk_io_throttle = mock.Mock(return_value=False)
        b.get_limited_rates = mock.Mock(return_value={
            'cpu_rate': 0.3, 'mem_rate': 0.5,
            'disk_io_rate': {'read': 10, 'write': 10,
                             'read_iops': 2000, 'write_iops': 2000},
        })
        with mock.patch.object(balancer_mod.app_utils, 'get_app_resource_usage', return_value=usage), \
                mock.patch.object(balancer_mod.app_utils, 'get_cgroup_path_by_pid',
                                  return_value=usage['cgroup_paths'][0]), \
                mock.patch.object(b, '_is_io_limit_reached', return_value=True), \
                mock.patch.object(b, '_claim_swap_growth_slot', return_value=False), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils.callback_manager,
                                  'send_callback_notification'), \
                mock.patch.object(balancer_mod, '_emit_control_events'):
            b.set_resource_limit('test-app', 'test app', 'low')
        self.assertFalse(b.all_limits.apps['app-test.scope'].limit_parts['io_limited'])

    def test_a_deferred_io_cap_is_dropped_if_the_app_was_restored_meanwhile(self):
        """The reclaim runs with no lock held, so a UI restore can land in the
        middle.  Writing io.max then would leave a cap with no registry entry to
        ever take it off again."""
        b = _balancer()
        usage = self._io_and_mem_usage()
        b.control_manager.adjust_resources = mock.Mock(return_value=True)

        def restore_during_reclaim(*a, **k):
            b.all_limits.apps.pop('app-test.scope', None)
            return types.SimpleNamespace(
                reclaimed_bytes=0, elapsed_ms=0, ok=True, reason="noop")

        b.control_manager.reclaim_memory_to_target = mock.Mock(
            side_effect=restore_during_reclaim)
        b.io_ctl.set_disk_io_throttle = mock.Mock(return_value=True)
        b.get_limited_rates = mock.Mock(return_value={
            'cpu_rate': 0.3, 'mem_rate': 0.5,
            'disk_io_rate': {'read': 10, 'write': 10,
                             'read_iops': 2000, 'write_iops': 2000},
        })
        with mock.patch.object(balancer_mod.app_utils, 'get_app_resource_usage', return_value=usage), \
                mock.patch.object(balancer_mod.app_utils, 'get_cgroup_path_by_pid',
                                  return_value=usage['cgroup_paths'][0]), \
                mock.patch.object(b, '_is_io_limit_reached', return_value=True), \
                mock.patch.object(b, '_claim_swap_growth_slot', return_value=False), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils.callback_manager,
                                  'send_callback_notification'), \
                mock.patch.object(balancer_mod, '_emit_control_events'):
            b.set_resource_limit('test-app', 'test app', 'low')
        b.io_ctl.set_disk_io_throttle.assert_not_called()

    def test_an_io_only_manual_limit_is_applied_immediately(self):
        """Nothing to reclaim means nothing to protect, so deferring would only
        delay the user's cap."""
        b = _balancer()
        order = []
        self.assertTrue(self._run_manual_limit_with_io(b, order, mem_rate=None))
        self.assertEqual(order, ['io.max'])

    def test_manual_limit_rejects_an_auto_limited_target_cgroup(self):
        b = _balancer()
        b.all_limits.apps['session-8740.scope'] = _limited('session-8740.scope', cpu_mem=True)
        usage = {
            'cgroup_paths': ['/user.slice/user-1000.slice/session-8740.scope'],
            'pids': [111],
        }

        with mock.patch.object(balancer_mod.app_utils, 'get_app_resource_usage', return_value=usage), \
                mock.patch.object(balancer_mod.app_utils, 'get_cgroup_path_by_pid', return_value=usage['cgroup_paths'][0]), \
                mock.patch.object(b.control_manager, 'adjust_resources') as adjust, \
                mock.patch.object(b.io_ctl, 'set_disk_io_throttle') as set_io:
            result = b.set_resource_limit('optimum-app', 'optimum-cli', 'low')

        self.assertIn('already auto-limited', result['skipped'])
        adjust.assert_not_called()
        set_io.assert_not_called()
        self.assertEqual(b.all_limits.apps['session-8740.scope'].source, 'auto')

    def test_manual_limit_rejects_an_extra_cgroup_of_an_auto_limit(self):
        b = _balancer()
        entry = _limited('primary.scope', cpu_mem=True)
        entry.cgroups = ['primary.scope', 'session-8740.scope']
        b.all_limits.apps['primary.scope'] = entry
        usage = {
            'cgroup_paths': ['/user.slice/user-1000.slice/session-8740.scope'],
            'pids': [111],
        }

        with mock.patch.object(balancer_mod.app_utils, 'get_app_resource_usage', return_value=usage), \
                mock.patch.object(balancer_mod.app_utils, 'get_cgroup_path_by_pid', return_value=usage['cgroup_paths'][0]), \
                mock.patch.object(b.control_manager, 'adjust_resources') as adjust:
            result = b.set_resource_limit('optimum-app', 'optimum-cli', 'low')

        self.assertIn('session-8740.scope', result['skipped'])
        adjust.assert_not_called()
        self.assertIs(b.all_limits.apps['primary.scope'], entry)

    def test_auto_limit_skips_a_manual_limited_target_cgroup(self):
        b = _balancer()
        entry = _limited('session-8740.scope', cpu_mem=True)
        entry.source = 'manual'
        b.all_limits.apps['session-8740.scope'] = entry
        target = {
            'app': {'name': 'optimum-cli'},
            'process': {'name': 'optimum-cli'},
            'extra_cgroups': [],
        }

        with mock.patch.object(b.control_manager, 'adjust_resources') as adjust, \
                mock.patch.object(b.io_ctl, 'set_disk_io_throttle') as set_io:
            b._apply_resource_limits(
                target, 'session-8740.scope', {'cpu_rate': 0.3, 'mem_rate': 0.1},
                is_controlled=True,
            )

        adjust.assert_not_called()
        set_io.assert_not_called()
        self.assertIs(b.all_limits.apps['session-8740.scope'], entry)

    def test_bare_shell_yields_to_a_script_representative(self):
        self.assertFalse(_is_identifiable_representative('bash', 'bash'))
        self.assertTrue(_is_identifiable_representative(
            'bash', 'bash /opt/tools/optimum-cli export openvino'))

    def test_bare_python_yields_to_a_script_representative(self):
        self.assertFalse(_is_identifiable_representative('python3', 'python3 -i'))
        self.assertTrue(_is_identifiable_representative(
            'python3', 'python3 /opt/workloads/run.py --fast'))

    def test_disk_candidate_uses_the_dominant_pid_not_an_arbitrary_scope_member(self):
        monitor = ResourceMonitor.__new__(ResourceMonitor)
        monitor._get_top_processes = mock.Mock(return_value=[{
            'pids': {101, 202},
            'cgroup': '/user.slice/user-1000.slice/session-5383.scope',
            'names': {'bash', 'MainThread'},
            'cmdlines': {
                '/bin/bash --init-file shellIntegration-bash.sh',
                'node bootstrap-fork --type=extensionHost',
            },
            'dominant_pid': 202,
            'dominant_name': 'MainThread',
            'dominant_cmdline': 'node bootstrap-fork --type=extensionHost',
            'score': 10,
            'io_read_rate': 1,
            'io_write_rate': 2,
            'io_read_iops': 3,
            'io_write_iops': 4,
            'io_per_disk': {},
            'extra_cgroups': [],
        }])
        monitor.try_match_app = mock.Mock(return_value={
            'id': 'bootstrap-fork', 'name': 'bootstrap-fork',
        })

        candidate = monitor.get_top_disk_io_consumers()[0]

        self.assertEqual(candidate['process']['pid'], 202)
        self.assertEqual(candidate['process']['cmdline'], 'node bootstrap-fork --type=extensionHost')
        self.assertEqual(candidate['cgroup'], '/user.slice/user-1000.slice/session-5383.scope')

    def test_auto_limit_row_exposes_the_representative_process_pid(self):
        b = _balancer()
        b._upsert_auto_limited(
            'tmux-spawn.scope', 'tmux-spawn.scope', 'Tmux Spawn', {'cpu_rate': 0.3},
            resource_limited=True,
            io_limited=False,
            priority='low',
            is_controlled=False,
            limit_reason='system_pressure',
            pressure_level='critical',
            cgroups=['tmux-spawn.scope'],
            pids=[101, 102],
            representative_pid=101,
        )

        rows = b.get_auto_limited_apps()['apps']
        self.assertEqual(rows[0]['representative_pid'], 101)

    def test_auto_limit_row_lists_live_processes_for_each_limited_scope(self):
        b = _balancer()
        b._upsert_auto_limited(
            'tmux-spawn.scope', 'tmux-spawn.scope', 'Tmux Spawn', {'cpu_rate': 0.3},
            resource_limited=True,
            io_limited=False,
            priority='low',
            is_controlled=False,
            limit_reason='system_pressure',
            pressure_level='critical',
            cgroups=['tmux-spawn.scope'],
        )
        process = mock.Mock()
        process.is_running.return_value = True
        process.status.return_value = 'running'
        process.name.return_value = 'worker'
        process.cmdline.return_value = ['worker', '--batch']

        with mock.patch.object(balancer_mod.app_utils, 'get_pids_in_cgroup', return_value=[101]), \
                mock.patch.object(balancer_mod.psutil, 'Process', return_value=process):
            rows = b.get_auto_limited_apps()['apps']

        self.assertEqual(rows[0]['scope_processes'], {
            'tmux-spawn.scope': [{
                'pid': 101,
                'process_name': 'worker',
                'cmdline': 'worker --batch',
            }],
        })

    def test_auto_limit_row_orders_representative_process_first(self):
        b = _balancer()
        b._upsert_auto_limited(
            'session-7782.scope', 'session-7782.scope', 'optimum-cli', {'disk_io_rate': {}},
            resource_limited=False,
            io_limited=True,
            priority='undefined',
            is_controlled=False,
            limit_reason='disk_pressure',
            pressure_level='critical',
            cgroups=['session-7782.scope'],
            pids=[1974342, 2014356],
            representative_pid=2014356,
        )

        def process_for(pid):
            process = mock.Mock()
            process.is_running.return_value = True
            process.status.return_value = 'running'
            if pid == 2014356:
                process.name.return_value = 'python'
                process.cmdline.return_value = ['python', 'optimum-cli']
            else:
                process.name.return_value = 'sshd'
                process.cmdline.return_value = ['sshd: user [priv]']
            return process

        with mock.patch.object(balancer_mod.app_utils, 'get_pids_in_cgroup', return_value=[1974342, 2014356]), \
                mock.patch.object(balancer_mod.psutil, 'Process', side_effect=process_for):
            rows = b.get_auto_limited_apps()['apps']

        self.assertEqual(rows[0]['scope_processes']['session-7782.scope'][0]['pid'], 2014356)

    def test_bpf_exit_persists_stopped_status(self):
        intercept = AppIntercept.__new__(AppIntercept)
        intercept.handled_processes = {197}
        intercept.app_live_pids = {'bench': {197}}
        intercept.monitored_app_launched = {197: ('bench.scope', 'bench', '', '')}
        intercept.pending_exit_events = {}
        intercept.is_process_alive = mock.Mock(return_value=False)

        with mock.patch.object(app_intercept_mod.app_utils.callback_manager,
                               'send_callback_notification') as notify:
            intercept.handle_exit_event(197, 'bench.scope', 'bench', '', '')

        notify.assert_called_once_with({
            'app_id': 'bench.scope',
            'app_name': 'bench',
            'status': 'stopped',
            'purpose': 'app',
        }, store=True)

    def test_processes_in_one_cgroup_render_as_one_control_instance(self):
        with mock.patch.object(
                balance_service_mod, 'get_app_processes_for_app',
                side_effect=lambda name, **_: {
                    'bootstrap-fork': [101], 'server-main.js': [102],
                }.get(name, [])), \
                mock.patch.object(balance_service_mod, '_runtime_status_for_pid', return_value='Running'), \
                mock.patch.object(balance_service_mod, '_cgroup_for_pid', return_value='session-5383.scope'), \
                mock.patch.object(balance_service_mod, '_exact_cgroup_member_pids', return_value=[101, 102, 103]), \
                mock.patch.object(balance_service_mod, '_process_name_for_pid',
                                  side_effect=lambda pid, fallback: {101: 'bootstrap-fork', 102: 'server-main.js', 103: 'worker'}.get(pid, fallback)), \
                mock.patch.object(balance_service_mod, '_cmdline_for_pid', return_value='bootstrap-fork'):
            rows, summary, runtime = balance_service_mod._build_process_scope_snapshot(
                app_id='bootstrap.id',
                app_name='bootstrap',
                process_names=['bootstrap-fork', 'server-main.js'],
                app_status='a_limited',
                limited_pid_snapshot=[101],
                limited_cgroup_snapshot=['session-5383.scope'],
            )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['cgroup'], 'session-5383.scope')
        self.assertEqual(rows[0]['process_name'], 'bootstrap-fork')
        self.assertEqual(rows[0]['scope_processes'], [
            {'pid': 101, 'process_name': 'bootstrap-fork', 'cmdline': 'bootstrap-fork'},
            {'pid': 102, 'process_name': 'server-main.js', 'cmdline': 'bootstrap-fork'},
            {'pid': 103, 'process_name': 'worker', 'cmdline': 'bootstrap-fork'},
        ])
        self.assertEqual(rows[0]['limit_status'], 'Limited')
        self.assertEqual((summary, runtime), ('Limited', 'Running'))

    def test_every_matched_process_in_a_shared_cgroup_is_listed_under_its_own_name(self):
        """A launcher and its child under two configured names share one session scope.

        The row lists both matched processes (not the unrelated scope members), and the
        representative PID is a process of the row's own name, so name and PID agree.
        """
        cmdlines = {201: 'gnai-claude --wrap', 202: 'claude --verbose',
                    203: 'gnai-claude --wrap', 204: 'claude --verbose', 150: 'sshd: user'}
        with mock.patch.object(
                balance_service_mod, 'get_app_processes_for_app',
                side_effect=lambda name, **_: {
                    'claude': [202, 204], 'gnai-claude': [201, 203],
                }.get(name, [])), \
                mock.patch.object(balance_service_mod, '_runtime_status_for_pid', return_value='Running'), \
                mock.patch.object(balance_service_mod, '_cgroup_for_pid', return_value='session-1.scope'), \
                mock.patch.object(balance_service_mod, '_exact_cgroup_member_pids',
                                  return_value=[150, 201, 202, 203, 204]), \
                mock.patch.object(balance_service_mod, '_process_name_for_pid',
                                  side_effect=lambda pid, fallback: fallback), \
                mock.patch.object(balance_service_mod, '_cmdline_for_pid',
                                  side_effect=lambda pid, fallback: cmdlines[pid]):
            rows, _, _ = balance_service_mod._build_process_scope_snapshot(
                app_id='claude.id',
                app_name='claude',
                process_names=['claude', 'gnai-claude'],
                app_status='running',
                limited_pid_snapshot=[],
                limited_cgroup_snapshot=[],
            )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['process_name'], 'claude')
        self.assertEqual(rows[0]['pid'], 202)
        self.assertEqual(rows[0]['cmdline'], 'claude --verbose')
        self.assertEqual(rows[0]['app_processes'], [
            {'pid': 201, 'process_name': 'gnai-claude', 'cmdline': 'gnai-claude --wrap'},
            {'pid': 202, 'process_name': 'claude', 'cmdline': 'claude --verbose'},
            {'pid': 203, 'process_name': 'gnai-claude', 'cmdline': 'gnai-claude --wrap'},
            {'pid': 204, 'process_name': 'claude', 'cmdline': 'claude --verbose'},
        ])
        self.assertEqual([p['pid'] for p in rows[0]['scope_processes']], [150, 201, 202, 203, 204])

    def test_every_name_in_a_limited_shared_cgroup_is_locked(self):
        """Both names sharing a limited cgroup are locked, not just the row's label."""
        service = mock.Mock()
        service.get_limit_snapshot.return_value = {
            'limited': True, 'pids': [202], 'cgroups': ['session-1.scope'], 'limited_at': 1.0,
        }
        rows = [
            {'process_name': 'claude', 'limit_status': 'Limited', 'app_processes': [
                {'pid': 201, 'process_name': 'gnai-claude'},
                {'pid': 202, 'process_name': 'claude'},
            ]},
            {'process_name': 'helper', 'limit_status': 'Not Limited', 'app_processes': [
                {'pid': 301, 'process_name': 'helper'},
            ]},
        ]
        with mock.patch.object(balance_service_mod, '_service', service), \
                mock.patch.object(balance_service_mod, 'AIAppPriority'), \
                mock.patch.object(balance_service_mod, '_build_process_scope_snapshot',
                                  return_value=(rows, 'Partial Limited', 'Running')):
            names = balance_service_mod._limited_process_names_for_app(
                'claude.id', {'name': 'claude', 'process_names': ['claude', 'gnai-claude', 'helper']})

        self.assertEqual(names, {'claude', 'gnai-claude'})

    def test_scope_member_with_an_older_pid_does_not_replace_matched_representative(self):
        with mock.patch.object(
                balance_service_mod, 'get_app_processes_for_app', return_value=[197]), \
                mock.patch.object(balance_service_mod, '_runtime_status_for_pid', return_value='Running'), \
                mock.patch.object(balance_service_mod, '_cgroup_for_pid', return_value='session-5613.scope'), \
                mock.patch.object(balance_service_mod, '_exact_cgroup_member_pids', return_value=[104, 197]), \
                mock.patch.object(balance_service_mod, '_cmdline_for_pid',
                                  side_effect=lambda pid, fallback: 'benchmark_app --model model.xml' if pid == 197 else 'sshd: user [priv]'):
            rows, _, _ = balance_service_mod._build_process_scope_snapshot(
                app_id='session-5613.scope',
                app_name='bench',
                process_names=['benchmark_app'],
                app_status='running',
                limited_pid_snapshot=[],
                limited_cgroup_snapshot=[],
            )

        self.assertEqual(rows[0]['pid'], 197)
        self.assertEqual(rows[0]['cmdline'], 'benchmark_app --model model.xml')
        self.assertEqual([process['pid'] for process in rows[0]['scope_processes']], [104, 197])

    def test_later_matching_cgroup_stays_visible_without_inheriting_the_limit(self):
        with mock.patch.object(
                balance_service_mod, 'get_app_processes_for_app', return_value=[101, 102]), \
                mock.patch.object(balance_service_mod, '_runtime_status_for_pid', return_value='Running'), \
                mock.patch.object(
                    balance_service_mod, '_cgroup_for_pid',
                    side_effect=lambda pid, _fallback: {
                        101: 'bootstrap-limited.scope', 102: 'bootstrap-new.scope',
                    }[pid]), \
                mock.patch.object(balance_service_mod, '_cmdline_for_pid', return_value='bootstrap-fork'):
            rows, summary, runtime = balance_service_mod._build_process_scope_snapshot(
                app_id='bootstrap.id',
                app_name='bootstrap',
                process_names=['bootstrap-fork'],
                app_status='a_limited',
                limited_pid_snapshot=[101],
                limited_cgroup_snapshot=['bootstrap-limited.scope'],
            )

        self.assertEqual([row['cgroup'] for row in rows], [
            'bootstrap-limited.scope', 'bootstrap-new.scope',
        ])
        self.assertEqual([row['limit_status'] for row in rows], ['Limited', 'Not Limited'])
        self.assertEqual((summary, runtime), ('Partial Limited', 'Running'))

    def test_replacement_pid_in_limited_cgroup_remains_limited(self):
        """A cgroup limit outlives the PID that was present when it was applied."""
        with mock.patch.object(
                balance_service_mod, 'get_app_processes_for_app', return_value=[102]), \
                mock.patch.object(balance_service_mod, '_runtime_status_for_pid', return_value='Running'), \
                mock.patch.object(balance_service_mod, '_cgroup_for_pid', return_value='benchmark.scope'), \
                mock.patch.object(balance_service_mod, '_exact_cgroup_member_pids', return_value=[102]), \
                mock.patch.object(balance_service_mod, '_cmdline_for_pid', return_value='benchmark_app'):
            rows, summary, runtime = balance_service_mod._build_process_scope_snapshot(
                app_id='benchmark.id',
                app_name='benchmark',
                process_names=['benchmark_app'],
                app_status='a_limited',
                limited_pid_snapshot=[101],
                limited_cgroup_snapshot=['benchmark.scope'],
            )

        self.assertEqual(rows[0]['pid'], 102)
        self.assertEqual(rows[0]['limit_status'], 'Limited')
        self.assertEqual((summary, runtime), ('Limited', 'Running'))

    def test_stopped_configured_processes_remain_visible_for_identity_edits(self):
        with mock.patch.object(balance_service_mod, 'get_app_processes_for_app', return_value=[]):
            rows, summary, runtime = balance_service_mod._build_process_scope_snapshot(
                app_id='bench.scope',
                app_name='bench',
                process_names=['benchmark_app', 'code-server'],
                app_status='normal',
                limited_pid_snapshot=[],
                limited_cgroup_snapshot=[],
                app_cmdline='benchmark_app --model model.xml',
            )

        self.assertEqual([row['process_name'] for row in rows], ['benchmark_app', 'code-server'])
        self.assertTrue(all(row['runtime_status'] == 'Stopped' for row in rows))
        self.assertTrue(all(row['cmdline'] == 'benchmark_app --model model.xml' for row in rows))
        self.assertEqual((summary, runtime), ('No Running Process', 'Stopped'))

    def test_lock_to_manual_marks_the_auto_cgroup_scope_for_the_dashboard(self):
        b = _balancer()
        entry = _limited('bootstrap-one.scope', cpu_mem=True, public_id='bootstrap.id')
        entry.is_controlled = True
        entry.cgroups = ['bootstrap-one.scope', 'bootstrap-two.scope']
        b.all_limits.apps['bootstrap-one.scope'] = entry

        with mock.patch.object(balancer_mod, '_emit_control_events') as emit, \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils, 'callback_manager'):
            ok, message = b.lock_to_manual('bootstrap.id')

        self.assertTrue(ok, message)
        snapshot = b.get_limit_snapshot('bootstrap.id')
        self.assertEqual(snapshot['control_status'], 'MANUAL_LIMITED')
        self.assertTrue(snapshot['adopted_from_auto'])
        self.assertEqual(snapshot['cgroups'], ['bootstrap-one.scope', 'bootstrap-two.scope'])
        self.assertEqual([call.args[0] for call in emit.call_args_list], ['RECOVERED', 'APPLIED'])
        self.assertNotEqual(
            emit.call_args_list[0].kwargs['protection_id'],
            emit.call_args_list[1].kwargs['protection_id'],
        )

    def test_adopt_auto_limit_marks_the_auto_cgroup_scope_for_the_dashboard(self):
        b = _balancer()
        entry = _limited('bootstrap-one.scope', cpu_mem=True)
        entry.cgroups = ['bootstrap-one.scope', 'bootstrap-two.scope']
        b.all_limits.apps['bootstrap-one.scope'] = entry

        with mock.patch.object(balancer_mod, '_emit_control_events') as emit, \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils, 'callback_manager'):
            ok, message = b.adopt_auto_limit(
                'bootstrap-one.scope', 'bootstrap.id', 'bootstrap', 'low')

        self.assertTrue(ok, message)
        snapshot = b.get_limit_snapshot('bootstrap.id')
        self.assertEqual(snapshot['control_status'], 'MANUAL_LIMITED')
        self.assertTrue(snapshot['adopted_from_auto'])
        self.assertEqual(snapshot['cgroups'], ['bootstrap-one.scope', 'bootstrap-two.scope'])
        self.assertEqual([call.args[0] for call in emit.call_args_list], ['RECOVERED', 'APPLIED'])
        self.assertNotEqual(
            emit.call_args_list[0].kwargs['protection_id'],
            emit.call_args_list[1].kwargs['protection_id'],
        )


class SeparatedRestoreChannelTests(unittest.TestCase):
    """Separated policy means separated recovery: one timer, one channel."""

    def test_lifecycle_records_added_and_recovered_channels_symmetrically(self):
        b = _balancer()
        with mock.patch.object(control_events, 'emit_event') as emit, \
                mock.patch.object(control_events, 'read_boot_id', return_value='boot-1'), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils, 'callback_manager'):
            b._upsert_auto_limited(
                'app.scope', 'app-1', 'demo', {'disk_io_rate': {}},
                resource_limited=False, io_limited=True, priority='low',
                is_controlled=False, limit_reason='disk_pressure', pressure_level='critical',
                cgroups=['app.scope'], resource_parts={},
            )
            b._upsert_auto_limited(
                'app.scope', 'app-1', 'demo', {'cpu_rate': 0.3, 'mem_rate': 0.1},
                resource_limited=True, io_limited=False, priority='low',
                is_controlled=False, limit_reason='system_pressure', pressure_level='critical',
                cgroups=['app.scope'], resource_parts={'cpu': True, 'memory': True},
            )
            b._restore_channel('disk_io', 'full', 'test')
            b._restore_channel('sys', 'full', 'test')

        events = [
            {
                'event_id': str(index),
                'ts_utc': f'2026-01-01T00:00:0{index}+00:00',
                'event_type': call.args[0],
                'protection_id': call.kwargs['protection_id'],
                'resource_type': call.kwargs['resource_type'],
                'app_id': call.kwargs['app_id'],
                'source': call.kwargs['source'],
            }
            for index, call in enumerate(emit.call_args_list, start=1)
        ]

        lifecycle = control_lifecycle.summarize(events)[0]
        self.assertEqual(lifecycle['applied_resources'], ['cpu', 'disk_io', 'memory'])
        self.assertEqual(lifecycle['recovered_resources'], ['cpu', 'disk_io', 'memory'])
        self.assertEqual(lifecycle['active_resources'], [])
        self.assertEqual(lifecycle['status'], 'recovered')

    def test_disk_pressure_apply_records_only_disk_io(self):
        """Disk-pressure limiting caps only IO. The priority limit_rates still carry
        cpu_rate/mem_rate and a caller may hand a resource_parts that reflects the
        config rather than what was applied -- but resource_limited is False, so
        APPLIED must claim DISK_IO only. Otherwise CPU/memory show up applied, never
        recover, and stick as 'active'."""
        b = _balancer()
        with mock.patch.object(control_events, 'emit_event') as emit, \
                mock.patch.object(control_events, 'read_boot_id', return_value='boot-1'):
            b._upsert_auto_limited(
                'app.scope', 'app-1', 'demo',
                {'cpu_rate': 0.3, 'mem_rate': 0.1, 'disk_io_rate': {'read': 20}},
                resource_limited=False, io_limited=True, priority='low',
                is_controlled=False, limit_reason='disk_pressure',
                pressure_level='critical', cgroups=['app.scope'],
                resource_parts={'cpu': True, 'memory': True})
        self.assertEqual(
            [c.args[0] for c in emit.call_args_list],
            ['CONTROL_DISK_IO_LIMIT_APPLIED'])

    def test_sys_restore_leaves_the_disk_cap_alone(self):
        """CPU/memory being calm for 30 minutes says nothing about the disk, which has
        its own (much shorter) stability window."""
        b = _balancer()
        b.all_limits.apps['app.scope'] = _limited('app.scope', cpu_mem=True, io=True)

        b._restore_channel('sys', 'full', 'test')

        entry = b.all_limits.apps['app.scope']
        self.assertFalse(entry.limit_parts['cpu_mem_limited'])
        self.assertTrue(entry.limit_parts['io_limited'], "disk cap must survive a sys restore")
        self.assertEqual(b.io_ctl.restore_calls, [])

    def test_disk_restore_leaves_the_sys_cap_alone(self):
        b = _balancer()
        b.all_limits.apps['app.scope'] = _limited('app.scope', cpu_mem=True, io=True)

        b._restore_channel('disk_io', 'full', 'test')

        entry = b.all_limits.apps['app.scope']
        self.assertTrue(entry.limit_parts['cpu_mem_limited'])
        self.assertFalse(entry.limit_parts['io_limited'])
        self.assertEqual(b.io_ctl.restore_calls, [('app.scope', ['nvme0n1'])])
        self.assertEqual(b.control_manager.adjust_calls, [])

    def test_entry_leaves_the_registry_only_when_both_channels_are_free(self):
        b = _balancer()
        b.all_limits.apps['app.scope'] = _limited(
            'app.scope', cpu_mem=True, io=True, public_id='app-42')

        with mock.patch.object(balancer_mod.app_utils, 'update_app_status') as status, \
                mock.patch.object(balancer_mod.app_utils, 'callback_manager'):
            b._restore_channel('sys', 'full', 'test')
            self.assertIn('app.scope', b.all_limits.apps)
            status.assert_not_called()

            b._restore_channel('disk_io', 'full', 'test')
            self.assertNotIn('app.scope', b.all_limits.apps)
            # The DB row is keyed by the public id, not by the cgroup we addressed.
            status.assert_called_once_with('app-42', 'running')

    def test_restore_picks_an_app_that_carries_the_channel(self):
        """first_auto() would return the oldest entry regardless of channel and relax a
        cap whose own stability window has not elapsed."""
        b = _balancer()
        b.all_limits.apps['io-only.scope'] = _limited('io-only.scope', io=True)
        b.all_limits.apps['sys-only.scope'] = _limited('sys-only.scope', cpu_mem=True)

        with mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils, 'callback_manager'):
            b._restore_channel('sys', 'full', 'test')

        self.assertIn('io-only.scope', b.all_limits.apps)
        self.assertNotIn('sys-only.scope', b.all_limits.apps)
        self.assertEqual(b.io_ctl.restore_calls, [])

    def test_partial_restore_is_tracked_per_channel(self):
        """A single "partially_restored" flag let whichever channel relaxed first block
        the other one for good."""
        b = _balancer()
        b.all_limits.apps['app.scope'] = _limited('app.scope', cpu_mem=True, io=True)

        b._restore_channel('sys', 'partial', 'test')
        entry = b.all_limits.apps['app.scope']
        self.assertEqual(entry.partial_parts, {'sys': True, 'disk_io': False})
        self.assertEqual(entry.state, 'partially_restored')

        b._restore_channel('disk_io', 'partial', 'test')
        self.assertEqual(entry.partial_parts, {'sys': True, 'disk_io': True})
        # Both channels relaxed, each exactly once.
        self.assertEqual(len(b.io_ctl.set_calls), 1)
        self.assertEqual([c[1] for c in b.control_manager.adjust_calls], ['medium'])

    def test_partial_restore_advances_to_the_next_app(self):
        b = _balancer()
        first = _limited('first.scope', cpu_mem=True)
        first.partial_parts['sys'] = True
        b.all_limits.apps['first.scope'] = first
        b.all_limits.apps['second.scope'] = _limited('second.scope', cpu_mem=True)

        b._restore_channel('sys', 'partial', 'test')

        self.assertTrue(b.all_limits.apps['second.scope'].partial_parts['sys'])

    def test_nothing_to_restore_is_not_an_error(self):
        b = _balancer()
        b.all_limits.apps['io-only.scope'] = _limited('io-only.scope', io=True)
        self.assertFalse(b._restore_channel('sys', 'full', 'test'))
        self.assertIn('io-only.scope', b.all_limits.apps)

    def test_failed_full_restore_emits_terminal_failure_events(self):
        """A full restore that the kernel refuses leaves the cap on, so the
        lifecycle is not recovered -- it is terminally FAILED. The event names
        only the channel that was being lifted, even though the app is capped on
        both: the other channel's cap was never touched by this call."""
        b = _balancer()
        entry = _limited('app.scope', cpu_mem=True, io=True)
        entry.protection_id = 'protect-1'
        b.all_limits.apps['app.scope'] = entry
        b.control_manager.adjust_resources = mock.Mock(return_value=False)

        with mock.patch.object(balancer_mod, '_emit_control_events') as emit, \
                mock.patch.object(b, '_notify_auto_limit_changed'):
            self.assertFalse(b._restore_channel('sys', 'full', 'test'))

        emit.assert_called_once()
        action, parts = emit.call_args.args
        self.assertEqual(action, 'FAILED')
        self.assertEqual(parts, {'cpu_mem_limited': True, 'io_limited': False})
        self.assertEqual(emit.call_args.kwargs['protection_id'], 'protect-1')
        self.assertEqual(emit.call_args.kwargs['attributes']['cgroups'], ['app.scope'])
        # Still registered, so the next calm tick retries it.
        self.assertIn('app.scope', b.all_limits.apps)


def _sys_target(app_id='app.scope', rss=None, extras=()):
    """A sys-channel top-consumer sample shaped the way _apply_resource_limits reads it."""
    return {
        'app': {'id': app_id, 'name': 'demo'},
        'process': {'name': 'demo', 'pid': 111},
        'pids': [111],
        'public_app_id': 'app-1',
        'extra_cgroups': list(extras),
        'per_cgroup_mem_rss': dict(rss or {}),
        'per_cgroup_cpu': {},
        'resolved_priority': 'low',
    }


class SysLimitIoYieldTests(unittest.TestCase):
    """A CPU/memory cap and an io.max cap on the same app defeat each other: the
    app becomes a reclaim target whose swap writes go down the throttled path.
    The disk channel yields, through the normal restore so the books stay square."""

    def _apply(self, b, target=None, rates=None):
        with mock.patch.object(balancer_mod, '_emit_control_events'), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils, 'callback_manager'), \
                mock.patch.object(b, '_warn_on_shared_cgroups'):
            b._apply_resource_limits(
                target or _sys_target(), 'app.scope',
                rates or {'cpu_rate': 0.3, 'mem_rate': 0.3},
                False, is_disk_io_stressed=False, pressure_level='critical')

    def test_sys_cap_lifts_an_existing_io_cap_first(self):
        b = _balancer()
        entry = _limited('app.scope', io=True)
        b.all_limits.apps['app.scope'] = entry

        self._apply(b)

        self.assertEqual([c for c, _ in b.io_ctl.restore_calls], ['app.scope'])
        # Restored through the registry, not by a bare write: the flag is cleared,
        # so the disk timer will not try to restore a cap that is already gone.
        self.assertFalse(b.all_limits.apps['app.scope'].limit_parts['io_limited'])
        self.assertTrue(b.all_limits.apps['app.scope'].limit_parts['cpu_mem_limited'])

    def test_an_app_with_no_io_cap_is_left_alone(self):
        b = _balancer()
        b.all_limits.apps['app.scope'] = _limited('app.scope', cpu_mem=True)

        self._apply(b)

        self.assertEqual(b.io_ctl.restore_calls, [])

    def test_a_manual_io_cap_is_never_lifted(self):
        """A manual limit is the user's decision. The auto path skips the app
        entirely rather than quietly handing back a cap it did not apply."""
        b = _balancer()
        entry = _limited('app.scope', io=True)
        entry.source = 'manual'
        b.all_limits.apps['app.scope'] = entry

        self._apply(b)

        self.assertEqual(b.io_ctl.restore_calls, [])
        self.assertTrue(b.all_limits.apps['app.scope'].limit_parts['io_limited'])


class AutoMemoryCapTests(unittest.TestCase):
    """The auto memory cap has to be a cap on the app, not on the machine."""

    # _balancer() reports a 32000 MB machine.
    TOTAL_MB = 32000

    def _mem_high(self, b, target, rate=0.3):
        with mock.patch.object(balancer_mod, '_emit_control_events'), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils, 'callback_manager'), \
                mock.patch.object(b, '_warn_on_shared_cgroups'):
            b._apply_resource_limits(
                target, 'app.scope', {'cpu_rate': 0.3, 'mem_rate': rate},
                False, is_disk_io_stressed=False, pressure_level='critical')
        primary = [kwargs for cg, _, kwargs in b.control_manager.adjust_calls
                   if cg == 'app.scope']
        return primary[0]['mem_high']

    def test_a_small_app_is_capped_against_its_own_usage(self):
        """2000 MB app, 30% rate: the system share is 9600 MB, which is five times
        what the app holds -- writing that is not a limit, it is a no-op that still
        costs a registry entry and a restore."""
        b = _balancer()
        mem_high = self._mem_high(
            b, _sys_target(rss={'app.scope': 2000 * 1024 ** 2}))
        self.assertEqual(mem_high, 600)

    def test_a_working_set_larger_than_ram_is_held_to_the_system_share(self):
        """Working set counts swapped pages, so it can exceed MemTotal -- and then
        its share exceeds the machine's. memory.high is measured against RAM, so
        the system share is still the ceiling."""
        b = _balancer()
        b.control_manager.memory = types.SimpleNamespace(
            read_current=lambda cgroup: 29000 * 1024 ** 2,
            read_swap_current=lambda cgroup: 8000 * 1024 ** 2,
        )
        # 37000 MB * 0.3 = 11100 MB, more than 30% of a 32000 MB machine.
        self.assertEqual(self._mem_high(b, _sys_target()),
                         int(self.TOTAL_MB * 0.3))

    def test_usage_is_summed_across_every_cgroup_of_the_app(self):
        """mem_high is the app's total; _split_proportionally divides it afterwards.
        Sizing it off one cgroup would under-count a multi-scope app."""
        b = _balancer()
        target = _sys_target(
            rss={'app.scope': 2000 * 1024 ** 2, 'extra.scope': 2000 * 1024 ** 2},
            extras=('extra.scope',))
        with mock.patch.object(balancer_mod, '_emit_control_events'), \
                mock.patch.object(balancer_mod.app_utils, 'update_app_status'), \
                mock.patch.object(balancer_mod.app_utils, 'callback_manager'), \
                mock.patch.object(b, '_warn_on_shared_cgroups'):
            b._apply_resource_limits(
                target, 'app.scope', {'cpu_rate': 0.3, 'mem_rate': 0.3},
                False, is_disk_io_stressed=False, pressure_level='critical')
        caps = {cg: kwargs['mem_high'] for cg, _, kwargs in b.control_manager.adjust_calls}
        self.assertEqual(sum(caps.values()), 1200)

    def test_swapped_pages_still_count_as_the_working_set(self):
        """Reclaim moves anon pages out of RSS into swap. If the cap were sized on
        RSS alone, every successful reclaim would shrink the next cap -- a ratchet
        that ends with the app pinned at nothing."""
        b = _balancer()
        b.control_manager.memory = types.SimpleNamespace(
            read_current=lambda cgroup: 500 * 1024 ** 2,
            read_swap_current=lambda cgroup: 1500 * 1024 ** 2,
        )
        # No sampled RSS, so the cgroupfs fallback answers: 500 MB resident plus
        # 1500 MB swapped is the same 2000 MB working set as the test above.
        self.assertEqual(self._mem_high(b, _sys_target()), 600)

    def test_an_unreadable_app_falls_back_to_the_system_share(self):
        """A failed read is not 'the app uses nothing'. Writing 0 MB would put the
        app in permanent reclaim instead of limiting it."""
        b = _balancer()
        self.assertEqual(self._mem_high(b, _sys_target()),
                         int(self.TOTAL_MB * 0.3))

    def test_a_tiny_app_is_never_capped_at_zero(self):
        b = _balancer()
        mem_high = self._mem_high(
            b, _sys_target(rss={'app.scope': 2 * 1024 ** 2}), rate=0.3)
        self.assertEqual(mem_high, 1)


class EffectiveLimitDetailsTests(unittest.TestCase):
    def test_snapshot_exposes_all_active_io_limit_values(self):
        b = _balancer()
        b.all_limits.apps['io.scope'] = _limited('io.scope', cpu_mem=True, io=True)

        effective = b.get_limit_snapshot('io.scope')['effective']

        self.assertEqual(effective['cpu_mem'], {
            'limited': True, 'cpu_rate': 0.3, 'mem_rate': 0.1,
        })
        self.assertEqual(effective['disk_io'], {
            'limited': True,
            'disks': ['nvme0n1'],
            'read_mb_s': 20,
            'write_mb_s': 10,
            'read_iops': 8000,
            'write_iops': 1000,
        })


class MergeControlledAppProcessesTests(unittest.TestCase):
    def test_merge_adds_only_new_process_identities(self):
        cfg = _MergeCfg()
        service = mock.Mock()
        response_payload = {
            'id': 'existing.scope',
            'process_names': ['shared-worker', 'new-worker'],
            'bpf_name': ['existing-app', 'new-worker'],
        }

        with (
            mock.patch('config.config.b_config', cfg),
            mock.patch('smartune_api._token_is_valid', return_value=True),
            mock.patch.object(balance_service_mod, 'AIAppPriority') as db_model,
            mock.patch.object(balance_service_mod, '_service', service),
        ):
            response = balance_service_mod.app.test_client().post(
                '/app/merge_controlled_app_processes', json=response_payload,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['retcode'], 0)
        self.assertEqual(len(cfg.controlled_apps), 1)
        merged = cfg.controlled_apps[0]
        self.assertEqual(merged['commandline'], '/usr/bin/existing-app')
        self.assertEqual(merged['process_names'], ['existing-app', 'shared-worker', 'new-worker'])
        self.assertEqual(merged['bpf_name'], ['existing-app', 'new-worker'])
        db_model.update_record.assert_called_once()
        service.rebuild_controlled_map.assert_called_once()


class PurgeControlledAppTests(unittest.TestCase):
    def test_purge_keeps_config_when_active_manual_limit_cannot_restore(self):
        cfg = _MergeCfg()
        service = mock.Mock()
        service.get_limit_snapshot.return_value = {'limited': True, 'source': 'manual'}
        service.restore_resource.return_value = False

        with (
            mock.patch('config.config.b_config', cfg),
            mock.patch('smartune_api._token_is_valid', return_value=True),
            mock.patch.object(balance_service_mod, '_service', service),
        ):
            response = balance_service_mod.app.test_client().post(
                '/app/purge_controlled_app', json={'id': 'existing.scope'},
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.get_json()['retcode'], 0)
        self.assertEqual(len(cfg.controlled_apps), 1)
        self.assertEqual(cfg.writes, [])
        service.restore_resource.assert_called_once_with('existing.scope')

    def _purge(self, service):
        cfg = _MergeCfg()
        service.get_limit_snapshot.return_value = {'limited': False}
        with (
            mock.patch('config.config.b_config', cfg),
            mock.patch('smartune_api._token_is_valid', return_value=True),
            mock.patch.object(balance_service_mod, '_service', service),
            mock.patch.object(balance_service_mod, 'AIAppPriority'),
            mock.patch.object(balance_service_mod, 'adjust_oom_priority'),
        ):
            response = balance_service_mod.app.test_client().post(
                '/app/purge_controlled_app', json={'id': 'existing.scope'},
            )
        return response.get_json(), cfg

    def test_purge_unpins_cpu_affinity(self):
        service = mock.Mock()
        service.release_cpu_affinity.return_value = (True, "Affinity restored")
        body, cfg = self._purge(service)
        self.assertEqual(body['retcode'], 0, body)
        service.release_cpu_affinity.assert_called_once_with('existing.scope')
        self.assertEqual(cfg.controlled_apps, [])

    def test_purge_keeps_config_when_cpu_affinity_cannot_restore(self):
        """Deleting the app removes the only UI path to unpin it, so a failed unpin blocks the delete."""
        service = mock.Mock()
        service.release_cpu_affinity.return_value = (False, "restore cpuset.cpus failed: boom")
        body, cfg = self._purge(service)
        self.assertNotEqual(body['retcode'], 0)
        self.assertIn("CPU affinity", body['retmsg'])
        self.assertEqual(len(cfg.controlled_apps), 1)
        self.assertEqual(cfg.writes, [])
        service.remove_control.assert_not_called()


class SetToControlAffinityTests(unittest.TestCase):
    def _post(self, service, controlled):
        with (
            mock.patch('smartune_api._token_is_valid', return_value=True),
            mock.patch.object(balance_service_mod, '_service', service),
            mock.patch.object(balance_service_mod, 'AIAppPriority'),
            mock.patch.object(balance_service_mod, 'adjust_oom_priority'),
            mock.patch.object(balance_service_mod, 'restore_config_entry'),
            mock.patch.object(balance_service_mod, 'check_app_running_status', return_value="stopped"),
            mock.patch.object(balance_service_mod, 'callback_manager'),
        ):
            return balance_service_mod.app.test_client().post(
                '/app/set_to_control',
                json={'app_id': 'demo.scope', 'app_name': 'demo', 'controlled': controlled},
            ).get_json()

    def test_disabling_control_unpins_cpu_affinity(self):
        service = mock.Mock()
        service.release_cpu_affinity.return_value = (True, "not bound")
        self.assertEqual(self._post(service, False)['retcode'], 0)
        service.release_cpu_affinity.assert_called_once_with('demo.scope')

    def test_disable_still_succeeds_when_unpin_fails(self):
        service = mock.Mock()
        service.release_cpu_affinity.return_value = (False, "boom")
        self.assertEqual(self._post(service, False)['retcode'], 0)

    def test_enabling_control_leaves_affinity_alone(self):
        service = mock.Mock()
        self.assertEqual(self._post(service, True)['retcode'], 0)
        service.release_cpu_affinity.assert_not_called()


class AffinityReaperTests(unittest.TestCase):
    """A closed app is unpinned: its cgroup can outlive it (shared scope), and the
    leftover cpuset.cpus would pin whatever runs there next."""

    def _balancer(self, pids, alive):
        b = _balancer()
        b.control_manager.cpu = mock.Mock()
        b.control_manager.cpu.restore.return_value = (True, "ok")
        b._affinity_apps = {"app1": {"app_name": "demo", "pids": set(pids), "dirs": {"/cg/a.scope"}}}
        b._affinity_lock = threading.Lock()
        b._affinity_op_lock = threading.RLock()
        b._pid_gone_or_dying = lambda pid: pid not in alive
        return b

    def test_closed_app_is_unpinned_and_forgotten(self):
        b = self._balancer({10, 11}, alive=set())
        b._reap_closed_affinity()
        b.control_manager.cpu.restore.assert_called_once_with("/cg/a.scope")
        self.assertEqual(b._affinity_apps, {})

    def test_running_app_keeps_its_binding(self):
        b = self._balancer({10, 11}, alive={11})      # one tracked pid still alive
        b._reap_closed_affinity()
        b.control_manager.cpu.restore.assert_not_called()
        self.assertIn("app1", b._affinity_apps)

    def test_no_pid_snapshot_falls_back_to_running_status(self):
        b = self._balancer(set(), alive=set())
        with mock.patch.object(balancer_mod.app_utils, "check_app_running_status",
                               return_value="stopped"):
            b._reap_closed_affinity()
        b.control_manager.cpu.restore.assert_called_once_with("/cg/a.scope")

    def test_summary_lists_distinct_effective_cpus_of_pinned_cgroups(self):
        b = self._balancer({10}, alive={10})
        b._affinity_apps["app1"]["dirs"] = {"/cg/a.scope", "/cg/b.scope", "/cg/c.scope"}
        reads = {"/cg/a.scope": "2-5", "/cg/b.scope": "2-5", "/cg/c.scope": "0-1"}
        b.control_manager.cpu.read_cpus.side_effect = reads.get
        self.assertEqual(b.cpu_affinity_summary("app1"), ["2-5", "0-1"])   # cgroup-path order, deduplicated

    def test_summary_is_empty_for_an_unpinned_app(self):
        b = self._balancer({10}, alive={10})
        self.assertEqual(b.cpu_affinity_summary("other"), [])
        b.control_manager.cpu.read_cpus.assert_not_called()

    def test_successful_bind_is_remembered_and_failure_is_not(self):
        b = self._balancer({10}, alive={10})
        b._app_cgroup_targets = lambda *a: (["/cg/a.scope"], [10])
        b.control_manager.cpu.set_cpus.return_value = (True, "ok")
        with mock.patch("monitor.metrics.cpu.detect_core_groups",
                        return_value={"p_cores": [0, 1], "lpe_cores": [2, 3, 4, 5]}):
            self.assertTrue(b.set_cpu_affinity("app1", "demo", "lpe")[0])
            b.control_manager.cpu.remember_choice.assert_called_once_with("app1", "lpe", "2-5")
            b.control_manager.cpu.remember_choice.reset_mock()
            b.control_manager.cpu.set_cpus.return_value = (False, "boom")
            self.assertFalse(b.set_cpu_affinity("app1", "demo", "p")[0])
            b.control_manager.cpu.remember_choice.assert_not_called()

    def test_bind_and_unpin_tell_every_ui_to_refresh(self):
        """The Balance tab does not poll; without a pushed event other clients show stale state."""
        b = self._balancer({10}, alive=set())
        sent = []
        with mock.patch.object(balancer_mod.app_utils.callback_manager, "send_callback_notification",
                               side_effect=lambda data, store=False: sent.append(data)):
            b._reap_closed_affinity()                       # app exited -> unpinned
            b._app_cgroup_targets = lambda *a: (["/cg/a.scope"], [10])
            b.control_manager.cpu.set_cpus.return_value = (True, "ok")
            with mock.patch("monitor.metrics.cpu.detect_core_groups",
                            return_value={"p_cores": [0, 1], "lpe_cores": [2, 3, 4, 5]}):
                b.set_cpu_affinity("app1", "demo", "p")
        self.assertEqual([(d["app_id"], d["status"], d["purpose"]) for d in sent],
                         [("app1", "cpu_affinity_changed", "notify")] * 2)

    def test_release_unpins_tracked_dirs_even_when_app_reports_none(self):
        """An exited app reports no cgroups, but its shared scope may still be pinned."""
        b = self._balancer({10}, alive=set())
        b._app_cgroup_targets = lambda *a: ([], [])
        with mock.patch.object(balancer_mod.app_utils.callback_manager, "send_callback_notification"):
            self.assertEqual(b.release_cpu_affinity("app1"), (True, "Affinity restored"))
        b.control_manager.cpu.restore.assert_called_once_with("/cg/a.scope")
        self.assertEqual(b._affinity_apps, {})

    def test_release_keeps_failed_dirs_tracked_for_retry(self):
        b = self._balancer({10}, alive={10})
        b._affinity_apps["app1"]["dirs"] = {"/cg/a.scope", "/cg/b.scope"}
        b.control_manager.cpu.restore.side_effect = \
            lambda d: (True, "ok") if d == "/cg/a.scope" else (False, "ENOSPC")
        with mock.patch.object(balancer_mod.app_utils.callback_manager, "send_callback_notification"):
            ok, msg = b.release_cpu_affinity("app1")
        self.assertFalse(ok)
        self.assertIn("ENOSPC", msg)
        self.assertEqual(b._affinity_apps["app1"]["dirs"], {"/cg/b.scope"})

    def _restore_via_dialog(self, outcomes):
        b = self._balancer({10}, alive={10})
        b._app_cgroup_targets = lambda *a: (list(outcomes), [10])
        b.control_manager.cpu.restore.side_effect = lambda d: (True, outcomes[d])
        with mock.patch.object(balancer_mod.app_utils.callback_manager, "send_callback_notification"):
            return b.set_cpu_affinity("app1", "demo", "restore")

    def test_restore_message_is_one_line_when_every_cgroup_agrees(self):
        self.assertEqual(
            self._restore_via_dialog({"/cg/a.scope": "no restriction", "/cg/b.scope": "no restriction"}),
            (True, "demo restored: no restriction"))

    def test_restore_message_lists_each_cgroup_when_originals_differ(self):
        ok, msg = self._restore_via_dialog(
            {"/cg/a.scope": "no restriction", "/cg/b.scope": "CPU 2-3"})
        self.assertTrue(ok)
        self.assertEqual(msg, "demo restored: a.scope -> no restriction; b.scope -> CPU 2-3")

    def test_restore_of_an_app_reporting_no_cgroups_uses_its_tracked_ones(self):
        """Exited, but the reaper has not run yet: its shared scope is still pinned."""
        b = self._balancer({10}, alive=set())
        b._app_cgroup_targets = lambda *a: ([], [])
        b.control_manager.cpu.restore.return_value = (True, "no restriction")
        with mock.patch.object(balancer_mod.app_utils.callback_manager, "send_callback_notification"):
            self.assertEqual(b.set_cpu_affinity("app1", "demo", "restore"),
                             (True, "demo restored: no restriction"))
        b.control_manager.cpu.restore.assert_called_once_with("/cg/a.scope")
        self.assertEqual(b._affinity_apps, {})

    def test_tracked_fallback_still_honours_the_cgroup_selection(self):
        b = self._balancer({10}, alive=set())
        b._app_cgroup_targets = lambda *a: ([], [])
        with mock.patch.object(balancer_mod.app_utils.callback_manager, "send_callback_notification"):
            b.set_cpu_affinity("app1", "demo", "restore", target_cgroups=["other.scope"])
        b.control_manager.cpu.restore.assert_not_called()

    def test_failed_bind_also_rolls_back_the_cgroup_that_failed(self):
        """set_cpus can write and then refuse on the effective check; that cgroup is pinned too."""
        b = self._balancer({10}, alive={10})
        b._affinity_apps = {}
        b._app_cgroup_targets = lambda *a: (["/cg/a.scope", "/cg/b.scope"], [10])
        b.control_manager.cpu.set_cpus.side_effect = \
            lambda d, v: (True, "ok") if d == "/cg/a.scope" else (False, "effective mismatch")
        b.control_manager.cpu.is_bound.side_effect = lambda d: True
        with mock.patch("monitor.metrics.cpu.detect_core_groups",
                        return_value={"p_cores": [0, 1], "lpe_cores": [2, 3, 4, 5]}):
            self.assertEqual(b.set_cpu_affinity("app1", "demo", "p"), (False, "effective mismatch"))
        self.assertEqual([c.args[0] for c in b.control_manager.cpu.restore.call_args_list],
                         ["/cg/a.scope", "/cg/b.scope"])
        self.assertEqual(b._affinity_apps, {})

    def test_failed_switch_forgets_the_cgroups_it_unpinned(self):
        b = self._balancer({10}, alive={10})                 # app1 already pinned in a.scope
        b._app_cgroup_targets = lambda *a: (["/cg/a.scope", "/cg/b.scope"], [10])
        b.control_manager.cpu.set_cpus.side_effect = \
            lambda d, v: (True, "ok") if d == "/cg/a.scope" else (False, "write failed")
        b.control_manager.cpu.is_bound.side_effect = lambda d: d == "/cg/a.scope"
        with mock.patch("monitor.metrics.cpu.detect_core_groups",
                        return_value={"p_cores": [0, 1], "lpe_cores": [2, 3, 4, 5]}):
            self.assertFalse(b.set_cpu_affinity("app1", "demo", "lpe")[0])
        b.control_manager.cpu.restore.assert_called_once_with("/cg/a.scope")
        self.assertEqual(b._affinity_apps, {})

    def test_release_of_unbound_app_is_a_noop(self):
        b = self._balancer({10}, alive={10})
        self.assertEqual(b.release_cpu_affinity("other"), (True, "not bound"))
        b.control_manager.cpu.restore.assert_not_called()

    def test_manual_restore_stops_tracking(self):
        b = self._balancer({10}, alive={10})
        b._forget_affinity("app1", ["/cg/a.scope"])
        self.assertEqual(b._affinity_apps, {})


class FreqEventTests(unittest.TestCase):
    """Device frequency changes are recorded, per device rather than per app."""

    def _balancer(self):
        b = _balancer()
        b._freq_op_lock = threading.Lock()
        b.control_manager.freq = mock.Mock()
        return b

    def _changes(self, record):
        return [(call.args[1], call.kwargs["facts"]) for call in record.call_args_list]

    def test_limit_records_the_applied_range(self):
        b = self._balancer()
        b.control_manager.freq.set_range.return_value = (True, "ok", {"min_mhz": 300, "max_mhz": 800})
        with mock.patch.object(balancer_mod, "record_control_change") as record:
            ok, _, _ = b.set_freq(["gt0"], 300, 800)
        self.assertTrue(ok)
        (action, facts), = self._changes(record)
        self.assertEqual(action, "LIMITED")
        self.assertEqual((facts["units"], facts["range"]), ("gt0", "300-800 MHz"))
        self.assertEqual(facts["applied"], {"gt0": {"min_mhz": 300, "max_mhz": 800}})
        self.assertIsNone(record.call_args.kwargs["app_id"])

    def test_partial_failure_records_both_outcomes(self):
        b = self._balancer()
        b.control_manager.freq.set_range.side_effect = lambda uid, *a, **k: (
            (True, "ok", {"min_mhz": 400, "max_mhz": 1000}) if uid == "policy0"
            else (False, "write failed: Permission denied", None))
        with mock.patch.object(balancer_mod, "record_control_change") as record:
            ok, _, _ = b.set_freq(["policy0", "policy1"], 400, 1000)
        self.assertFalse(ok)
        changes = dict(self._changes(record))
        self.assertEqual(changes["LIMITED"]["units"], "policy0")
        self.assertEqual(changes["LIMIT_FAILED"]["units"], "policy1")
        self.assertIn("Permission denied", changes["LIMIT_FAILED"]["error"])

    def test_restoring_an_untouched_unit_records_nothing(self):
        b = self._balancer()
        b.control_manager.freq.limited_units.return_value = []
        b.control_manager.freq.restore.return_value = (True, "not limited by SmarTune")
        with mock.patch.object(balancer_mod, "record_control_change") as record:
            self.assertEqual(b.restore_freq(["gt0"]), (True, "ok"))
        record.assert_not_called()

    def test_failed_restore_is_recorded(self):
        b = self._balancer()
        b.control_manager.freq.limited_units.return_value = ["gt0"]
        b.control_manager.freq.restore.return_value = (False, "restore failed: busy")
        with mock.patch.object(balancer_mod, "record_control_change") as record:
            ok, _ = b.restore_freq()
        self.assertFalse(ok)
        (action, facts), = self._changes(record)
        self.assertEqual((action, facts["units"]), ("RESTORE_FAILED", "gt0"))


class SwapHandbackTests(unittest.TestCase):
    """Stopping smartune undoes what smartune did -- swap included.

    Swap is the one resource where "undo it" can cost more than leaving it:
    swapoff faults every page of the file back into RAM, so only the files
    holding nothing are taken on the way out.  Hence only_unused on both the
    shutdown and the start-up call.
    """

    def _balancer(self):
        b = _balancer()
        b.control_manager.release_swap = mock.Mock(return_value=[])
        b.control_manager.cpu = mock.Mock()
        b.control_manager.cpu.restore.return_value = (True, "ok")
        b.control_manager.freq = mock.Mock()
        b.control_manager.freq.limited_units.return_value = []
        b._affinity_apps = {}
        b._affinity_lock = threading.Lock()
        b._affinity_op_lock = threading.RLock()
        b._freq_op_lock = threading.Lock()
        b.bpf_monitor = types.SimpleNamespace(app_pending_queue=queue.Queue())
        b.app_priority_queue = queue.PriorityQueue()
        b.restore_all_limited_apps_resources = mock.Mock()
        b.network_controller = mock.Mock()
        return b

    def test_shutdown_unpins_cpu_affinity(self):
        b = self._balancer()
        b.shutdown()
        b.control_manager.cpu.restore_all.assert_called_once_with()

    def test_shutdown_records_each_unpinned_app(self):
        b = self._balancer()
        b._affinity_apps = {"app1": {"app_name": "App", "dirs": {"/cg/a.scope"}}}
        with mock.patch.object(balancer_mod, "record_control_change") as record:
            b.shutdown()
        b.control_manager.cpu.restore.assert_called_once_with("/cg/a.scope")
        record.assert_called_once()
        args, kwargs = record.call_args
        self.assertEqual(args, ("affinity", "RESTORED"))
        self.assertEqual((kwargs["app_id"], kwargs["trigger"], kwargs["cgroups"]),
                         ("app1", "shutdown", ["a.scope"]))
        self.assertEqual(b._affinity_apps, {})

    def test_shutdown_restores_device_frequencies(self):
        b = self._balancer()
        b.control_manager.freq.limited_units.return_value = ["gt0"]
        b.control_manager.freq.restore.return_value = (True, "300-2400 MHz")
        with mock.patch.object(balancer_mod, "record_control_change") as record:
            b.shutdown()
        b.control_manager.freq.restore.assert_called_once_with("gt0")
        b.control_manager.freq.restore_all.assert_called_once_with()
        args, kwargs = record.call_args
        self.assertEqual(args, ("freq", "RESTORED"))
        self.assertEqual(kwargs["trigger"], "shutdown")
        self.assertEqual(kwargs["facts"]["units"], "gt0")

    def test_shutdown_hands_back_only_the_files_holding_nothing(self):
        b = self._balancer()
        b.shutdown()
        b.control_manager.release_swap.assert_called_once_with(
            dry_run=False, only_unused=True)

    def test_shutdown_releases_swap_after_restoring_limits(self):
        """Order matters: a restored app may fault its pages straight back in,
        so the limits come off first and swap goes last."""
        b = self._balancer()
        order = []
        b.restore_all_limited_apps_resources.side_effect = \
            lambda *a, **k: order.append("limits")
        b.control_manager.release_swap.side_effect = \
            lambda *a, **k: order.append("swap") or []
        b.shutdown()
        self.assertEqual(order, ["limits", "swap"])

    def test_a_failed_release_does_not_stop_the_service_exiting(self):
        b = self._balancer()
        b.control_manager.release_swap.side_effect = OSError("swapoff: busy")
        b.shutdown()   # must not raise
        self.assertFalse(b.is_running)

    def test_an_already_stopped_service_releases_nothing(self):
        b = self._balancer()
        b.is_running = False
        b.shutdown()
        b.control_manager.release_swap.assert_not_called()

    def test_startup_reclaims_what_a_reboot_left_behind(self):
        """We never write /etc/fstab, so after a reboot the files are still on
        disk but nothing swapped them on -- gigabytes nobody owns."""
        b = self._balancer()
        b._reclaim_orphaned_swap()
        b.control_manager.release_swap.assert_called_once_with(
            dry_run=False, only_unused=True)

    def test_a_failed_startup_reclaim_does_not_stop_the_service_starting(self):
        b = self._balancer()
        b.control_manager.release_swap.side_effect = OSError("no such dir")
        b._reclaim_orphaned_swap()   # must not raise


if __name__ == "__main__":
    unittest.main(verbosity=2)
