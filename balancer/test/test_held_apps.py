# Copyright (c) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for holding a low-priority app that launches under critical pressure.

* ``controller/process_control``: a pid is only trusted together with its start time.
* ``DynamicBalancer``: the held-app queue never signals a process that is gone or
  whose pid was recycled (drain, cancel, shutdown), and survives concurrent use.
* ``AppIntercept``: which apps the kernel may hold, that a task the kernel stopped is
  never left stopped unless we queued it, the orphan sweep, and the queue hand-off.

The eBPF side itself needs root: see ``bpf_send_signal_stop_probe.py``.

Run:  python3 balancer/test/test_held_apps.py
"""

import os
import queue
import signal
import subprocess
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

from controller import process_control  # noqa: E402
from controller import app_intercept as ai_mod  # noqa: E402
from controller.app_intercept import AppIntercept  # noqa: E402
from balancer.balancer import DynamicBalancer, MaxPriorityQueue  # noqa: E402
import balancer.balancer as balancer_mod  # noqa: E402


def _spawn_stopped():
    """A real process, stopped, as a held app is."""
    p = subprocess.Popen(["sleep", "60"])
    os.kill(p.pid, signal.SIGSTOP)
    deadline = time.monotonic() + 3
    while _state(p.pid) != "T" and time.monotonic() < deadline:
        time.sleep(0.01)
    return p


def _state(pid):
    with open(f"/proc/{pid}/stat") as f:
        return f.read().rsplit(")", 1)[1].split()[0]


def _reap(p):
    p.kill()
    p.wait()


def _entry(p, app_name="App", start_time="real", **extra):
    if start_time == "real":
        start_time = process_control.proc_start_time(p.pid)
    return dict({"pid": p.pid, "start_time": start_time, "app_name": app_name,
                 "app_id": app_name.lower() + ".id", "comm": "c", "filename": "f"}, **extra)


class ProcessIdentityTests(unittest.TestCase):
    def test_start_time_of_a_live_process(self):
        self.assertIsInstance(process_control.proc_start_time(os.getpid()), int)

    def test_start_time_of_a_gone_process_is_none(self):
        p = subprocess.Popen(["true"])
        p.wait()
        self.assertIsNone(process_control.proc_start_time(p.pid))

    def test_same_process_needs_the_matching_start_time(self):
        p = subprocess.Popen(["sleep", "60"])
        self.addCleanup(_reap, p)
        real = process_control.proc_start_time(p.pid)
        self.assertTrue(process_control.is_same_process(p.pid, real))
        self.assertFalse(process_control.is_same_process(p.pid, real + 1))
        self.assertFalse(process_control.is_same_process(p.pid, None))


class LimitSettleTests(unittest.TestCase):
    """After limiting a hog, the next candidate waits for the limit to bite.

    The cached top-consumer list is walked one entry per critical tick, so without this
    a slow memory.high reclaim on the first hog sends the loop on to the session, the
    shell, the editor -- apps that were never the problem.
    """

    def _balancer(self, level="critical", reclaiming=False, last=None):
        b = object.__new__(DynamicBalancer)
        b.control_manager = types.SimpleNamespace(
            current_level=level,
            controller=types.SimpleNamespace(reclaim_in_progress=lambda: reclaiming))
        if last is not None:
            b._last_sys_limit_at = last
        return b

    def _tick(self, hold):
        b = object.__new__(DynamicBalancer)
        b.top_prefetcher = mock.Mock()
        b.top_prefetcher.cache_age.return_value = 0.0
        b._hold_for_limit_to_settle = mock.Mock(return_value=hold)
        b._tick_memory_reclaim = mock.Mock()
        b._handle_critical_pressure = mock.Mock(return_value=(False, False, None, None))
        b._refilter_held_batch = mock.Mock()
        b._update_dominant_flag_from_top = mock.Mock()
        b._target_has_auto_cpu_mem_limit = mock.Mock(return_value=True)   # nothing to apply
        state = mock.Mock()
        state.top_data_at = 0.0
        state.candidate_floor_active = False
        state.top_consume_apps = [{"app": {"id": "x"}}]
        state.stale_top_batch_reason.return_value = None
        b._tick_separated_policy(state, "critical", "low", True)
        return b, state

    def test_a_held_tick_takes_no_target_and_samples_nothing_but_still_reclaims(self):
        b, state = self._tick(hold=True)
        b._tick_memory_reclaim.assert_called_once()                # L2 keeps running
        b.top_prefetcher.resolve_for_critical.assert_not_called()  # no wasted sampling
        b._handle_critical_pressure.assert_not_called()
        self.assertEqual(len(state.top_consume_apps), 1)           # candidate list untouched

    def test_a_tick_that_is_not_held_picks_a_target(self):
        b, state = self._tick(hold=False)
        b._handle_critical_pressure.assert_called_once()

    def test_first_limit_is_never_held(self):
        self.assertFalse(self._balancer()._hold_for_limit_to_settle())

    def test_live_level_below_critical_holds(self):
        """The tick may only be running because the peak latch kept an old critical."""
        b = self._balancer(level="high")
        self.assertTrue(b._hold_for_limit_to_settle())

    def test_holds_right_after_a_limit(self):
        b = self._balancer(last=time.monotonic() - 3)
        self.assertTrue(b._hold_for_limit_to_settle())

    def test_holds_while_the_reclaim_is_running(self):
        b = self._balancer(reclaiming=True, last=time.monotonic() - 30)
        self.assertTrue(b._hold_for_limit_to_settle())

    def test_wait_grows_with_each_limit_in_an_episode(self):
        b = object.__new__(DynamicBalancer)
        waits = []
        for n in (1, 2, 3, 4, 5, 9):
            b._sys_limit_count = n
            waits.append(b._limit_wait_seconds())
        self.assertEqual(waits, [5.0, 15.0, 45.0, 120.0, 120.0, 120.0])

    def test_second_limit_waits_longer_than_the_first(self):
        b = self._balancer(last=time.monotonic() - 10)
        b._sys_limit_count = 1
        self.assertFalse(b._hold_for_limit_to_settle())     # 10 s > 5 s
        b._sys_limit_count = 2
        self.assertTrue(b._hold_for_limit_to_settle())      # 10 s < 15 s

    def test_back_off_resets_when_pressure_leaves_critical(self):
        b = self._balancer(level="high", last=time.monotonic() - 10)
        b._sys_limit_count = 3
        b._hold_for_limit_to_settle()
        self.assertEqual(b._sys_limit_count, 0)

    def test_back_off_resets_for_a_new_episode(self):
        b = self._balancer(last=time.monotonic() - 400)
        b._sys_limit_count = 4
        self.assertFalse(b._hold_for_limit_to_settle())
        self.assertEqual(b._sys_limit_count, 0)

    def test_goes_on_once_the_reclaim_is_done(self):
        b = self._balancer(reclaiming=False, last=time.monotonic() - 30)
        self.assertFalse(b._hold_for_limit_to_settle())

    def test_does_not_wait_forever_for_a_reclaim(self):
        b = self._balancer(reclaiming=True, last=time.monotonic() - 200)
        self.assertFalse(b._hold_for_limit_to_settle())


class CandidateFloorTests(unittest.TestCase):
    """Each candidate on the cached top list is judged on its own usage.

    The batch-level test passes the whole batch when its leader is big, so the entries
    behind a limited hog (session, shell, editor) were limited too.
    """
    TOTAL_MB = 32 * 1024            # floor: 25 % cpu, or 15 % of 32 GB = 4.8 GB

    def _balancer(self):
        b = object.__new__(DynamicBalancer)
        b.resource_monitor = types.SimpleNamespace(get_total_memory=lambda: self.TOTAL_MB)
        return b

    @staticmethod
    def _cand(name, cpu, mem_gb):
        return {"process": {"name": name, "cpu_avg": cpu, "mem_rss": mem_gb}}

    def test_small_cpu_and_small_memory_is_below_the_floor(self):
        self.assertTrue(self._balancer()._below_candidate_floor(self._cand("gnome-shell", 3.0, 0.3)))

    def test_either_big_cpu_or_big_memory_clears_the_floor(self):
        b = self._balancer()
        self.assertFalse(b._below_candidate_floor(self._cand("cpu-hog", 40.0, 0.2)))
        self.assertFalse(b._below_candidate_floor(self._cand("mem-hog", 1.0, 6.0)))

    def test_exactly_at_the_floor_is_kept(self):
        b = self._balancer()
        self.assertFalse(b._below_candidate_floor(self._cand("edge", 25.0, 0.1)))
        self.assertFalse(b._below_candidate_floor(self._cand("edge", 1.0, 4.8)))

    def _state(self, *cands):
        state = mock.Mock()
        state.top_data_at = 0.0
        state.top_consume_apps = list(cands)
        return state

    def test_repeated_empty_passes_look_less_often(self):
        b = self._balancer()
        b.top_prefetcher = mock.Mock()
        delays = []
        for _ in range(6):
            state = self._state()
            state.schedule_recheck.side_effect = delays.append
            b._back_off_no_candidate(state, "nothing")
        self.assertEqual(delays, [3.0, 6.0, 12.0, 24.0, 30.0, 30.0])

    def test_an_old_streak_does_not_slow_a_new_episode(self):
        b = self._balancer()
        b.top_prefetcher = mock.Mock()
        b._empty_streak = 4
        b._last_empty_at = time.monotonic() - 500
        state = self._state()
        b._back_off_no_candidate(state, "nothing")
        state.schedule_recheck.assert_called_once_with(3.0)

    def test_small_entries_are_skipped_and_the_next_big_one_is_kept(self):
        b = self._balancer()
        b._sys_limit_count = 0
        state = self._state(self._cand("shell", 2.0, 0.3), self._cand("claude", 5.0, 0.8),
                            self._cand("hog2", 60.0, 7.0))
        b._skip_candidates_below_floor(state)
        self.assertEqual([c["process"]["name"] for c in state.top_consume_apps], ["hog2"])
        self.assertEqual(b._sys_limit_count, 0)           # skipping is not a limit

    def test_nothing_left_asks_for_a_fresh_sample_and_looks_again_soon(self):
        b = self._balancer()
        b._sys_limit_count = 0
        b.top_prefetcher = mock.Mock()
        state = self._state(self._cand("shell", 2.0, 0.3), self._cand("claude", 5.0, 0.8))
        b._skip_candidates_below_floor(state)
        state.drop_top_batch.assert_called_once()
        b.top_prefetcher.start.assert_called_once_with("no_candidate", force=True)
        state.schedule_recheck.assert_called_once_with(3.0)
        # An empty list is not a limit: it must not push the next real limit out.
        self.assertEqual(b._sys_limit_count, 0)
        self.assertFalse(hasattr(b, "_last_sys_limit_at"))

    def _fetch_tick(self, apps):
        b = self._balancer()
        b._sys_limit_count = 0
        b.control_manager = types.SimpleNamespace(current_level="critical")
        b._hold_for_limit_to_settle = mock.Mock(return_value=False)
        b._skip_candidates_below_floor = mock.Mock()
        b._tick_memory_reclaim = mock.Mock()
        b.top_prefetcher = mock.Mock()
        b.top_prefetcher.cache_age.return_value = 0.0
        b.top_prefetcher.resolve_for_critical.return_value = (apps, True)
        b._drop_excluded_candidates = lambda a: a
        b._refilter_held_batch = mock.Mock()
        b._update_dominant_flag_from_top = mock.Mock()
        b._handle_critical_pressure = mock.Mock(return_value=(False, False, None, None))
        b._target_has_auto_cpu_mem_limit = mock.Mock(return_value=True)
        state = mock.Mock()
        state.top_data_at = 0.0
        state.top_consume_apps = []
        state.stale_top_batch_reason.return_value = None
        state.keep_top_batch.side_effect = lambda a, *rest: setattr(state, "top_consume_apps", a)
        b._tick_separated_policy(state, "critical", "low", True)
        return b, state

    def test_one_large_consumer_and_a_few_small_ones_keeps_the_floor(self):
        b, state = self._fetch_tick([self._cand("hog", 40.0, 20.0), self._cand("a", 8.0, 1.0),
                                     self._cand("b", 8.0, 1.0)])
        self.assertTrue(state.candidate_floor_active)
        b._skip_candidates_below_floor.assert_called_once()

    def test_small_ones_that_add_up_lift_the_floor_even_behind_a_hog(self):
        # five 4 GB apps = 20 GB of 32 GB: each below the per-app bar, together over 50 %.
        smalls = [self._cand(f"s{i}", 5.0, 4.0) for i in range(4)]
        b, state = self._fetch_tick([self._cand("hog", 40.0, 6.0)] + smalls)
        self.assertFalse(state.candidate_floor_active)
        b._skip_candidates_below_floor.assert_not_called()

    def test_many_small_apps_and_no_hog_are_all_fair_game(self):
        b, state = self._fetch_tick([self._cand(f"s{i}", 20.0, 1.0) for i in range(4)])   # cpu 80 %
        self.assertFalse(state.candidate_floor_active)

    def test_the_large_consumers_do_not_count_towards_the_sum(self):
        """A 20 GB hog alone is over 50 % of memory; it must not lift the floor for the small ones."""
        b = self._balancer()
        self.assertFalse(b._small_candidates_add_up(
            [self._cand("hog", 10.0, 20.0), self._cand("a", 2.0, 0.5)]))
        self.assertTrue(b._small_candidates_add_up(
            [self._cand("hog", 10.0, 20.0)] + [self._cand(f"s{i}", 2.0, 4.0) for i in range(4)]))


class InstanceIdentityTests(unittest.TestCase):
    """An uncontrolled app is an instance (one scope); only a controlled app is one thing across
    all its cgroups.  Matching on the app's *name* made every other `stress` look limited as soon
    as one scope was: five look-alike hogs, all 'already limited', one capped -- and the
    pressure stayed critical for the 35 s the run lasted."""

    def _balancer(self, **entry):
        b = object.__new__(DynamicBalancer)
        b.all_limits = balancer_mod.LimitRegistry()
        b.all_limits.apps["smt-stress-5.scope"] = balancer_mod.LimitedApp(
            public_app_id="stress", app_name="stress", source="auto", limit_rates={},
            limit_parts={"cpu_mem_limited": True, "io_limited": False},
            cgroups=["smt-stress-5.scope"], **entry)
        return b

    @staticmethod
    def _cand(cgroup, app_id="stress"):
        return {"app": {"id": app_id}, "cgroup": f"/user.slice/app.slice/{cgroup}", "cgroup_id": cgroup,
                "process": {"name": "stress"}}

    def test_the_limited_scope_itself_is_limited(self):
        b = self._balancer()
        self.assertTrue(b._target_has_auto_cpu_mem_limit(self._cand("smt-stress-5.scope"), "smt-stress-5.scope"))

    def test_a_second_instance_with_the_same_name_is_not(self):
        b = self._balancer()
        self.assertFalse(b._target_has_auto_cpu_mem_limit(self._cand("smt-stress-3.scope"), "smt-stress-3.scope"))

    def test_a_controlled_app_is_one_thing_across_its_cgroups(self):
        b = self._balancer(is_controlled=True)
        # sampled under another of its cgroups, but it is the same app
        self.assertTrue(b._target_has_auto_cpu_mem_limit(self._cand("smt-stress-3.scope"), "smt-stress-3.scope"))

    def test_an_extra_cgroup_of_the_limited_entry_counts(self):
        b = self._balancer()
        b.all_limits.apps["smt-stress-5.scope"].cgroups.append("smt-stress-6.scope")
        self.assertTrue(b._target_has_auto_cpu_mem_limit(self._cand("smt-stress-6.scope"), "smt-stress-6.scope"))


class LiveCandidateTests(unittest.TestCase):
    """The candidate about to be limited is checked as it is now, not as it was sampled."""
    TOTAL_MB = 32 * 1024

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.usage = {}            # cgroup -> (current bytes, swap bytes, cpu usec)

    def _cgroup(self, name, procs, current_gb=0.0, swap_gb=0.0):
        d = os.path.join(self.root, name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "cgroup.procs"), "w") as h:
            h.write("".join(f"{p}\n" for p in procs))
        self.usage[name] = (int(current_gb * 1024 ** 3), int(swap_gb * 1024 ** 3), 0)

    def _balancer(self):
        b = object.__new__(DynamicBalancer)
        usage = self.usage
        memory = types.SimpleNamespace(
            get_full_path=lambda cg: os.path.join(self.root, cg),
            read_current=lambda cg: usage.get(cg, (0, 0, 0))[0],
            read_swap_current=lambda cg: usage.get(cg, (0, 0, 0))[1],
            read_cpu_usec=lambda cg: usage.get(cg, (0, 0, 0))[2])
        b.control_manager = types.SimpleNamespace(memory=memory)
        b.resource_monitor = types.SimpleNamespace(get_total_memory=lambda: self.TOTAL_MB)
        return b

    @staticmethod
    def _target(pids=(111,), extra=()):
        return {"process": {"name": "stress", "pid": pids[0] if pids else None},
                "pids": list(pids), "extra_cgroups": list(extra)}

    def test_a_cgroup_with_no_live_process_is_rejected(self):
        self._cgroup("old.scope", [], current_gb=0.0)
        b = self._balancer()
        self.assertFalse(b._revalidate_candidate(self._target(), "old.scope", floor_active=True))

    def test_a_cgroup_that_is_gone_is_rejected(self):
        b = self._balancer()
        self.assertFalse(b._revalidate_candidate(self._target(), "never-existed.scope", floor_active=True))

    def test_live_pids_replace_the_sampled_snapshot(self):
        """The reaper watches entry.pids: a snapshot of dead pids is what made it 'restore' a live app."""
        self._cgroup("hog.scope", [4242, 4243], current_gb=9.0)
        b = self._balancer()
        target = self._target(pids=(111, 112))
        self.assertTrue(b._revalidate_candidate(target, "hog.scope", floor_active=True))
        self.assertEqual(target["pids"], [4242, 4243])
        self.assertEqual(target["process"]["pid"], 4242)

    def test_a_large_working_set_passes_without_a_cpu_reading(self):
        self._cgroup("hog.scope", [7], current_gb=6.0)          # 6 GB of 32 GB, over the 15 % bar
        b = self._balancer()
        b._live_cpu_pct = mock.Mock(side_effect=AssertionError("no CPU reading should be needed"))
        self.assertTrue(b._revalidate_candidate(self._target(), "hog.scope", floor_active=True))

    def test_swap_counts_towards_the_working_set(self):
        """A hog already half in swap has a small RSS; it is still the hog."""
        self._cgroup("hog.scope", [7], current_gb=1.0, swap_gb=8.0)
        b = self._balancer()
        b._live_cpu_pct = mock.Mock(return_value=0.0)
        self.assertTrue(b._revalidate_candidate(self._target(), "hog.scope", floor_active=True))

    def test_a_small_idle_candidate_is_rejected_when_the_floor_applies(self):
        self._cgroup("shell.scope", [7], current_gb=0.3)
        b = self._balancer()
        b._live_cpu_pct = mock.Mock(return_value=2.0)
        self.assertFalse(b._revalidate_candidate(self._target(), "shell.scope", floor_active=True))

    def test_a_small_but_busy_candidate_is_kept_on_its_live_cpu(self):
        self._cgroup("spin.scope", [7], current_gb=0.3)
        b = self._balancer()
        b._live_cpu_pct = mock.Mock(return_value=60.0)
        self.assertTrue(b._revalidate_candidate(self._target(), "spin.scope", floor_active=True))

    def test_small_apps_are_fair_game_when_they_add_up(self):
        self._cgroup("small.scope", [7], current_gb=0.3)
        b = self._balancer()
        b._live_cpu_pct = mock.Mock(side_effect=AssertionError("size is not checked in this mode"))
        self.assertTrue(b._revalidate_candidate(self._target(), "small.scope", floor_active=False))

    def _batch(self, *names):
        return [{"process": {"name": n, "cpu_avg": 5.0}, "cgroup": f"/x/{n}", "extra_cgroups": []}
                for n in names]

    def test_small_apps_that_now_add_up_are_fair_game_even_if_the_sample_said_otherwise(self):
        """The floor flag comes from a sample that, in a fast climb, can be taken while the hogs
        are still half grown.  Six 4.4 GB apps are each under the per-app bar (4.8 GB) but are
        26 GB together; judged live they add up, so none of them may be refused."""
        names = [f"s{i}.scope" for i in range(6)]
        for n in names:
            self._cgroup(n, [100], current_gb=4.4)
        b = self._balancer()
        b._live_cpu_pct = mock.Mock(return_value=20.0)
        self.assertTrue(b._revalidate_candidate(self._target(), names[0], floor_active=True,
                                                candidates=self._batch(*names)))

    def test_one_small_app_among_idle_ones_is_still_refused(self):
        self._cgroup("a.scope", [1], current_gb=1.0)
        self._cgroup("b.scope", [2], current_gb=0.5)
        b = self._balancer()
        b._live_cpu_pct = mock.Mock(return_value=3.0)
        with mock.patch.object(balancer_mod, "logger") as log:
            ok = b._revalidate_candidate(self._target(), "a.scope", floor_active=True,
                                         candidates=self._batch("a.scope", "b.scope"))
        self.assertFalse(ok)
        self.assertIn("not a large consumer now", log.info.call_args.args[0])

    def test_extra_cgroups_are_summed(self):
        self._cgroup("a.scope", [1], current_gb=2.5)
        self._cgroup("b.scope", [2], current_gb=2.5)            # 5 GB together, over the bar
        b = self._balancer()
        b._live_cpu_pct = mock.Mock(return_value=0.0)
        self.assertTrue(b._revalidate_candidate(self._target(extra=("b.scope",)), "a.scope", floor_active=True))

    def _policy_tick(self, valid, candidates=1, extra_state=None):
        b = object.__new__(DynamicBalancer)
        b._hold_for_limit_to_settle = mock.Mock(return_value=False)
        b._tick_memory_reclaim = mock.Mock()
        b._refilter_held_batch = mock.Mock()
        b._update_dominant_flag_from_top = mock.Mock()
        b._skip_candidates_below_floor = mock.Mock()
        b._handle_critical_pressure = mock.Mock(return_value=(True, False, "x.scope", {}))
        b._target_has_auto_cpu_mem_limit = mock.Mock(return_value=False)
        b._target_still_present = mock.Mock(return_value=True)
        b._revalidate_candidate = mock.Mock(side_effect=valid if isinstance(valid, list) else None,
                                            return_value=valid if not isinstance(valid, list) else None)
        b._apply_resource_limits = mock.Mock(return_value=True)
        state = mock.Mock()
        state.top_data_at = 0.0
        state.candidate_floor_active = True
        state.reach_threshold = True
        state.top_consume_apps = [{"process": {"name": f"x{i}"}} for i in range(candidates)]
        state.stale_top_batch_reason.return_value = None
        # Like the real state: dropping the batch empties the list the rest of the pass reads.
        state.drop_top_batch.side_effect = lambda: state.top_consume_apps.clear()
        b.top_prefetcher = mock.Mock()
        b._tick_separated_policy(state, "critical", "low", True)
        return b, state

    def test_a_rejected_only_candidate_is_not_limited_and_does_not_crash_the_pass(self):
        """Regression: the back-off drops the whole list, and the code after it then popped the
        head of the now-empty list ('pop from empty list' -> 'Error in monitor loop')."""
        b, state = self._policy_tick(valid=False)
        b._apply_resource_limits.assert_not_called()
        state.drop_top_batch.assert_called_once()
        state.schedule_recheck.assert_called_once_with(3.0)     # a fresh sample, looked at again soon
        b.top_prefetcher.start.assert_called_once_with("no_candidate", force=True)
        self.assertEqual(getattr(b, "_sys_limit_count", 0), 0)  # and the limit pacing is untouched

    def test_a_dead_first_candidate_is_stepped_over_in_the_same_pass(self):
        """It used to cost a whole idle_check_interval (10 s) per dead entry."""
        b, state = self._policy_tick(valid=[False, False, True], candidates=3)
        self.assertEqual(b._revalidate_candidate.call_count, 3)
        b._apply_resource_limits.assert_called_once()
        self.assertEqual(getattr(b, "_sys_limit_count", 0), 1)  # the one limit
        state.schedule_recheck.assert_not_called()
        self.assertEqual(getattr(b, "_empty_streak", 0), 0)

    def test_the_back_off_says_why_each_candidate_was_passed_over(self):
        """'no usable candidate' alone cannot be diagnosed from a log (it was not, once)."""
        b, _ = self._policy_tick_with(limited_first=True, valid=[False])
        messages = [c.args[0] % c.args[1:] if len(c.args) > 1 else c.args[0]
                    for c in b._test_logger.info.call_args_list]
        joined = " | ".join(messages)
        self.assertIn("no usable candidate in the held list", joined)
        self.assertIn("x0: already limited", joined)
        self.assertIn("x1: failed the live check", joined)

    def _policy_tick_with(self, limited_first, valid):
        b = object.__new__(DynamicBalancer)
        b._hold_for_limit_to_settle = mock.Mock(return_value=False)
        b._tick_memory_reclaim = mock.Mock()
        b._refilter_held_batch = mock.Mock()
        b._update_dominant_flag_from_top = mock.Mock()
        b._skip_candidates_below_floor = mock.Mock()
        b._handle_critical_pressure = mock.Mock(return_value=(True, False, "x.scope", {}))
        b._target_has_auto_cpu_mem_limit = mock.Mock(side_effect=[limited_first, False])
        b._target_still_present = mock.Mock(return_value=True)
        b._revalidate_candidate = mock.Mock(side_effect=valid)
        b._apply_resource_limits = mock.Mock(return_value=True)
        b.top_prefetcher = mock.Mock()
        state = mock.Mock()
        state.top_data_at = 0.0
        state.candidate_floor_active = True
        state.reach_threshold = True
        state.top_consume_apps = [{"process": {"name": "x0"}}, {"process": {"name": "x1"}}]
        state.stale_top_batch_reason.return_value = None
        state.drop_top_batch.side_effect = lambda: state.top_consume_apps.clear()
        with mock.patch.object(balancer_mod, "logger") as log:
            b._tick_separated_policy(state, "critical", "low", True)
        b._test_logger = log
        return b, state

    def test_at_most_one_limit_per_pass(self):
        b, _ = self._policy_tick(valid=[True, True], candidates=2)
        b._apply_resource_limits.assert_called_once()

    def test_all_candidates_dead_is_one_back_off_not_one_per_entry(self):
        b, state = self._policy_tick(valid=[False, False, False], candidates=3)
        b._apply_resource_limits.assert_not_called()
        self.assertEqual(b._empty_streak, 1)
        state.schedule_recheck.assert_called_once()

    def test_a_valid_candidate_is_limited(self):
        b, _ = self._policy_tick(valid=True)
        b._apply_resource_limits.assert_called_once()


class HeldBatchFreshnessTests(unittest.TestCase):
    """A newer top-consumer sample replaces the held batch, and a dead batch is re-checked soon."""

    def _run(self, held_age, cache_age):
        b = object.__new__(DynamicBalancer)
        b._hold_for_limit_to_settle = mock.Mock(return_value=False)
        b._tick_memory_reclaim = mock.Mock()
        b._refilter_held_batch = mock.Mock()
        b._update_dominant_flag_from_top = mock.Mock()
        b._skip_candidates_below_floor = mock.Mock()
        b._handle_critical_pressure = mock.Mock(return_value=(False, False, None, None))
        b._target_has_auto_cpu_mem_limit = mock.Mock(return_value=True)
        b._small_candidates_add_up = mock.Mock(return_value=False)
        b._drop_excluded_candidates = lambda apps: apps
        b.top_prefetcher = mock.Mock()
        b.top_prefetcher.cache_age.return_value = cache_age
        b.top_prefetcher.resolve_for_critical.return_value = ([{"process": {"name": "new"}}], True)
        state = mock.Mock()
        state.top_data_at = time.time() - held_age
        state.top_consume_apps = [{"process": {"name": "old"}}]
        state.stale_top_batch_reason.return_value = None
        state.keep_top_batch.side_effect = lambda apps, *a: setattr(state, "top_consume_apps", apps)
        state.drop_top_batch.side_effect = lambda: setattr(state, "top_consume_apps", [])
        b._tick_separated_policy(state, "critical", "low", True)
        return b, state

    def test_a_clearly_newer_sample_replaces_the_held_batch(self):
        b, state = self._run(held_age=80.0, cache_age=4.0)
        state.drop_top_batch.assert_called()
        b.top_prefetcher.resolve_for_critical.assert_called_once()

    def test_a_barely_newer_sample_does_not(self):
        b, state = self._run(held_age=20.0, cache_age=18.0)
        b.top_prefetcher.resolve_for_critical.assert_not_called()

    def test_schedule_recheck_brings_the_next_pass_forward(self):
        from balancer.balancer import _MonitorLoopState
        state = _MonitorLoopState(default_idle_check_interval=10.0, idle_check_interval=10.0)
        state.current_time = 1000.0
        state.last_check_time = 1000.0
        state.schedule_recheck(5.0)
        self.assertEqual(state.last_check_time + state.idle_check_interval, 1005.0)   # due in 5 s
        state.schedule_recheck(120.0)                                                # never later than idle
        self.assertEqual(state.last_check_time + state.idle_check_interval, 1010.0)


class EarlyPrefetchTests(unittest.TestCase):
    """The climb is looked at every pass, and the slope arm resamples at most every 10 s."""

    def _balancer(self, rise, cache_age, pre_oom=False):
        b = object.__new__(DynamicBalancer)
        b.control_manager = types.SimpleNamespace(
            is_memory_pre_oom=pre_oom, swap=types.SimpleNamespace(mem_rise_rate=lambda: rise))
        b.top_prefetcher = mock.Mock()
        b.top_prefetcher.cache_age.return_value = cache_age
        return b

    def _run(self, b):
        state = types.SimpleNamespace(prev_pre_oom=False)
        b._maybe_prefetch_early(state)
        return b.top_prefetcher.start.call_args_list

    def test_climbing_with_an_old_cache_warms_it(self):
        calls = self._run(self._balancer(rise=0.2, cache_age=60.0))
        self.assertEqual([c.args for c in calls], [("memory_climbing",)])

    def test_climbing_with_a_young_cache_does_not_resample(self):
        self.assertEqual(self._run(self._balancer(rise=0.2, cache_age=4.0)), [])

    def test_no_climb_no_prefetch(self):
        self.assertEqual(self._run(self._balancer(rise=0.01, cache_age=999.0)), [])

    def test_entering_the_pre_oom_band_still_fires_once(self):
        b = self._balancer(rise=0.0, cache_age=999.0, pre_oom=True)
        state = types.SimpleNamespace(prev_pre_oom=False)
        b._maybe_prefetch_early(state)
        b._maybe_prefetch_early(state)                     # still in the band: an edge, not a level
        self.assertEqual(b.top_prefetcher.start.call_count, 1)


class HeldQueueTests(unittest.TestCase):
    """The balancer side of the held-app queue."""

    def _balancer(self):
        b = object.__new__(DynamicBalancer)
        b.app_priority_queue = MaxPriorityQueue()
        b.bpf_monitor = types.SimpleNamespace(app_pending_queue=queue.Queue())
        return b

    def setUp(self):
        patcher = mock.patch.object(balancer_mod, "app_utils")
        self.app_utils = patcher.start()
        self.addCleanup(patcher.stop)

    def test_drain_skips_gone_entries_and_resumes_the_next(self):
        b = self._balancer()
        live = _spawn_stopped()
        self.addCleanup(_reap, live)
        gone = subprocess.Popen(["true"])
        gone.wait()
        # The dead one outranks the live one, so it is tried first.
        b.app_priority_queue.put((_entry(gone, "Dead"), 100))
        b.app_priority_queue.put((_entry(live, "Live"), 10))
        state = mock.Mock()
        state.top_data_at = 0.0

        b._drain_pending_app_queue(state)

        time.sleep(0.1)
        self.assertNotEqual(_state(live.pid), "T")
        self.app_utils.update_app_status.assert_called_once_with("live.id", "running")
        state.reset.assert_called_once_with()
        self.assertTrue(b.app_priority_queue.empty())

    def _run_release_loop_once(self, b, level):
        """Run one iteration of the release loop with the given system level."""
        b.is_running = True
        b.control_manager = types.SimpleNamespace(current_level=level)

        def stop(_seconds):
            b.is_running = False
        with mock.patch.object(balancer_mod.time, "sleep", side_effect=stop):
            b._run_held_release_loop()

    def test_release_loop_resumes_when_not_critical(self):
        # Needs no monitor loop and no disk-level information: it must still
        # release while the monitor thread is stuck in a slow limit write.
        b = self._balancer()
        p = _spawn_stopped()
        self.addCleanup(_reap, p)
        b.app_priority_queue.put((_entry(p), 10))

        self._run_release_loop_once(b, "high")

        time.sleep(0.1)
        self.assertNotEqual(_state(p.pid), "T")
        self.app_utils.update_app_status.assert_called_once_with("app.id", "running")

    def test_release_loop_keeps_holding_while_critical(self):
        b = self._balancer()
        p = _spawn_stopped()
        self.addCleanup(_reap, p)
        b.app_priority_queue.put((_entry(p), 10))

        self._run_release_loop_once(b, "critical")

        self.assertEqual(_state(p.pid), "T")
        self.assertFalse(b.app_priority_queue.empty())

    def test_drain_does_not_resume_a_recycled_pid(self):
        b = self._balancer()
        other = _spawn_stopped()  # holds the pid the entry claims, but is not that process
        self.addCleanup(_reap, other)
        b.app_priority_queue.put((_entry(other, start_time=1), 10))
        state = mock.Mock()
        state.top_data_at = 0.0

        b._drain_pending_app_queue(state)

        self.assertEqual(_state(other.pid), "T")
        self.app_utils.update_app_status.assert_not_called()
        state.reset.assert_called_once_with()

    def test_drain_resets_state_even_when_every_entry_is_gone(self):
        b = self._balancer()
        gone = subprocess.Popen(["true"])
        gone.wait()
        b.app_priority_queue.put((_entry(gone, start_time=5), 10))
        state = mock.Mock()
        state.top_data_at = 0.0
        b._drain_pending_app_queue(state)
        state.reset.assert_called_once_with()

    def test_drain_survives_a_process_that_dies_before_the_signal(self):
        b = self._balancer()
        p = _spawn_stopped()
        self.addCleanup(_reap, p)
        b.app_priority_queue.put((_entry(p), 10))
        state = mock.Mock()
        state.top_data_at = 0.0
        with mock.patch.object(balancer_mod.os, "kill", side_effect=ProcessLookupError):
            b._drain_pending_app_queue(state)  # must not raise
        state.reset.assert_called_once_with()
        self.app_utils.update_app_status.assert_not_called()

    def test_cancel_relaunch_never_kills_a_recycled_pid(self):
        b = self._balancer()
        bystander = subprocess.Popen(["sleep", "60"])
        self.addCleanup(_reap, bystander)
        b.app_priority_queue.put((_entry(bystander, "X", start_time=1), 10))

        self.assertFalse(b.cancel_relaunch_by_app_id("x.id"))

        self.assertIsNone(bystander.poll())  # still running
        self.assertTrue(b.app_priority_queue.empty())

    def test_cancel_relaunch_kills_the_held_process(self):
        b = self._balancer()
        p = _spawn_stopped()
        b.app_priority_queue.put((_entry(p, "X"), 10))
        self.assertTrue(b.cancel_relaunch_by_app_id("x.id"))
        p.wait(timeout=3)
        self.assertEqual(p.returncode, -signal.SIGKILL)

    def test_shutdown_resumes_only_the_held_process_itself(self):
        b = self._balancer()
        held = _spawn_stopped()
        recycled = _spawn_stopped()
        self.addCleanup(_reap, held)
        self.addCleanup(_reap, recycled)
        b.bpf_monitor.app_pending_queue.put(_entry(held, "Held"))
        b.app_priority_queue.put((_entry(recycled, "Recycled", start_time=1), 10))

        b._resume_held_apps_on_exit()

        time.sleep(0.1)
        self.assertNotEqual(_state(held.pid), "T")
        self.assertEqual(_state(recycled.pid), "T")

    def test_queue_does_not_lose_entries_under_concurrent_use(self):
        q = MaxPriorityQueue()
        total, errors = 3000, []

        def producer():
            for i in range(total):
                q.put(({"app_id": "keep", "n": i}, i % 7))

        def remover():
            try:
                for _ in range(200):
                    q.remove_if(lambda item: item[0]["app_id"] == "drop")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=producer), threading.Thread(target=remover)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(q), total)


class HandleLoopShutdownTests(unittest.TestCase):
    """Shutdown closes the pending queue under a get() that is still waiting."""

    def _balancer(self, get):
        b = object.__new__(DynamicBalancer)
        b.is_running = True
        b.app_priority_queue = MaxPriorityQueue()
        b.bpf_monitor = types.SimpleNamespace(app_pending_queue=mock.Mock(get=get))
        return b

    def test_a_closed_queue_during_shutdown_ends_the_loop_quietly(self):
        b = self._balancer(None)

        def get(block, timeout):
            b.is_running = False
            raise OSError("handle is closed")
        b.bpf_monitor.app_pending_queue.get = get
        log = mock.Mock()
        with mock.patch.object(balancer_mod, "logger", log), \
                mock.patch.object(balancer_mod.time, "sleep") as sleep:
            b._run_handle_loop()
        log.error.assert_not_called()
        sleep.assert_not_called()

    def test_a_failure_while_running_is_still_reported(self):
        b = self._balancer(None)
        b.bpf_monitor.app_pending_queue.get = mock.Mock(side_effect=OSError("boom"))
        log = mock.Mock()
        # The loop ends from the sleep that follows the reported failure.
        with mock.patch.object(balancer_mod, "logger", log), \
                mock.patch.object(balancer_mod.time, "sleep",
                                  side_effect=lambda _: setattr(b, "is_running", False)):
            b._run_handle_loop()
        log.error.assert_called_once()


class _Table(dict):
    """Just enough of a BCC table: Key(), item access, items()."""

    class _K:
        def __init__(self):
            self.comm = b""
            self.value = 0

        def __hash__(self):
            return hash((self.comm, self.value))

        def __eq__(self, other):
            return (self.comm, self.value) == (other.comm, other.value)

    def Key(self):  # noqa: N802 - mirrors BCC
        return _Table._K()


class _Leaf:
    def __init__(self, value):
        self.value = value


def _intercept(**attrs):
    """An AppIntercept with none of the BPF/ControlManager machinery behind it."""
    ai = object.__new__(AppIntercept)
    ai.bpf = {"hold_comm": _Table(), "hold_gate": _Table(), "unacked": _Table()}
    ai._hold_keys = set()
    ai._near_miss_tokens = {}
    ai._near_miss_seen = {}
    ai._app_executables = {}
    ai._last_orphan_sweep = 0.0
    ai.monitored_apps = set()
    ai._app_map_index = {}
    ai._app_match_cfg = {}
    ai.monitored_app_launched = {}
    ai.app_live_pids = {}
    ai.handled_processes = set()
    ai.app_pending_queue = queue.Queue()
    ai._system_critical = threading.Event()
    for k, v in attrs.items():
        setattr(ai, k, v)
    return ai


class HoldListTests(unittest.TestCase):
    """Which apps the kernel is allowed to hold."""

    def _keys(self, apps, executables, cfg=None):
        ai = _intercept()
        ai.monitored_apps = set(apps)
        ai._app_map_index = {a.lower(): {"priority": p} for a, p in apps.items()}
        ai._sync_hold_map(executables, cfg or {})
        return {k.comm for k in ai.bpf["hold_comm"]}, ai

    def test_only_safe_low_priority_names_are_held_by_the_kernel(self):
        keys, _ = self._keys(
            {"Plain": "low", "Vip": "critical", "Inst": "low", "Interp": "low",
             "Long": "low", "Path": "low"},
            {"Plain": ["MyBench"],            # lower-cased
             "Vip": ["vipd"],                 # critical never waits
             "Inst": ["instd"],               # needs the cmdline
             "Interp": ["python3", "node"],   # would catch every python process
             "Long": ["averyveryverylongname"],  # comm would be a truncation
             "Path": ["bin/x"]},
            cfg={"inst": {"mode": "instance"}})
        self.assertEqual(keys, {b"mybench"})

    def test_names_longer_than_comm_are_not_held_by_the_kernel(self):
        # comm holds 15 bytes; the user-space matcher compares comm to the whole
        # name, so a longer name never matches there either.
        keys, _ = self._keys({"A": "low"}, {"A": ["a" * 15, "b" * 16]})
        self.assertEqual(keys, {b"a" * 15})

    def test_resync_adds_and_removes_names(self):
        keys, ai = self._keys({"A": "low"}, {"A": ["one"]})
        self.assertEqual(keys, {b"one"})
        ai._sync_hold_map({"A": ["two"]}, {})
        self.assertEqual({k.comm for k in ai.bpf["hold_comm"]}, {b"two"})
        ai._app_map_index["a"]["priority"] = "critical"
        ai._sync_hold_map({"A": ["two"]}, {})
        self.assertEqual(len(ai.bpf["hold_comm"]), 0)

    def test_an_app_unknown_to_the_db_is_not_held_by_the_kernel(self):
        ai = _intercept()
        ai.monitored_apps = {"Ghost"}
        ai._sync_hold_map({"Ghost": ["ghostd"]}, {})
        self.assertEqual(len(ai.bpf["hold_comm"]), 0)


class KernelHeldTaskTests(unittest.TestCase):
    """A task the kernel stopped must never stay stopped unless we queued it."""

    def _event(self, pid, held=1):
        return types.SimpleNamespace(pid=pid, type=1, held=held, comm=b"foo", filename=b"foo")

    def _fire(self, ai, decision, held=1):
        ai.bpf["events"] = mock.Mock(event=mock.Mock(return_value=self._event(4242, held)))
        ai._release_kernel_hold = mock.Mock()
        ai._ack_hold = mock.Mock()
        if isinstance(decision, Exception):
            ai._on_exec_event = mock.Mock(side_effect=decision)
        else:
            ai._on_exec_event = mock.Mock(return_value=decision)
        ai.print_event(0, None, 0)

    def test_released_when_the_event_is_not_ours(self):
        ai = _intercept()
        self._fire(ai, False)
        ai._release_kernel_hold.assert_called_once()
        ai._ack_hold.assert_not_called()

    def test_released_when_the_handler_fails(self):
        ai = _intercept()
        self._fire(ai, RuntimeError("boom"))
        ai._release_kernel_hold.assert_called_once()

    def test_kept_and_acknowledged_when_we_queued_it(self):
        ai = _intercept()
        self._fire(ai, True)
        ai._release_kernel_hold.assert_not_called()
        ai._ack_hold.assert_called_once_with(4242)

    def test_an_event_without_a_kernel_hold_touches_nothing(self):
        ai = _intercept()
        self._fire(ai, False, held=0)
        ai._release_kernel_hold.assert_not_called()
        ai._ack_hold.assert_not_called()

    def test_orphan_sweep_resumes_only_unacknowledged_stale_holds(self):
        ai = _intercept()
        now = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        old, fresh = _Table._K(), _Table._K()
        old.value, fresh.value = 11, 22
        ai.bpf["unacked"][old] = _Leaf(now - 10 * 10**9)
        ai.bpf["unacked"][fresh] = _Leaf(now)
        ai._release_kernel_hold = mock.Mock()
        ai.sweep_orphan_holds()
        ai._release_kernel_hold.assert_called_once()
        self.assertEqual(ai._release_kernel_hold.call_args[0][0], 11)

    def test_orphan_sweep_is_rate_limited(self):
        ai = _intercept()
        ai._release_kernel_hold = mock.Mock()
        ai.sweep_orphan_holds()
        ai.bpf["unacked"] = mock.Mock(side_effect=AssertionError("swept again"))
        ai.sweep_orphan_holds()  # within the interval: must not read the map

    def test_shutdown_disarms_the_gate_and_resumes_everything(self):
        ai = _intercept()
        k = _Table._K()
        k.value = 77
        ai.bpf["unacked"][k] = _Leaf(1)
        ai._release_kernel_hold = mock.Mock()
        ai.disable_kernel_hold()
        ai._release_kernel_hold.assert_called_once()
        self.assertEqual(ai._release_kernel_hold.call_args[0][0], 77)


class HandleMonitoredAppTests(unittest.TestCase):
    def setUp(self):
        for target in ("callback_manager", "update_app_status"):
            patcher = mock.patch.object(ai_mod.app_utils, target)
            setattr(self, target, patcher.start())
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(AppIntercept, "_warn_if_start_timeout")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_queues_with_the_start_time_while_critical(self):
        ai = _intercept()
        ai._system_critical.set()
        p = _spawn_stopped()
        self.addCleanup(_reap, p)

        self.assertTrue(ai.handle_monitored_app(p.pid, "c", "f", "App", "app.id"))

        item = ai.app_pending_queue.get_nowait()
        self.assertEqual(item["pid"], p.pid)
        self.assertEqual(item["start_time"], process_control.proc_start_time(p.pid))
        self.assertEqual(_state(p.pid), "T")  # still held
        self.update_app_status.assert_called_once_with("app.id", "pending")

    def test_resumes_when_the_system_recovered(self):
        ai = _intercept()  # critical flag not set
        p = _spawn_stopped()
        self.addCleanup(_reap, p)
        self.assertTrue(ai.handle_monitored_app(p.pid, "c", "f", "App", "app.id"))
        time.sleep(0.1)
        self.assertNotEqual(_state(p.pid), "T")
        self.assertTrue(ai.app_pending_queue.empty())

    def test_a_process_that_already_exited_is_not_queued(self):
        ai = _intercept()
        ai._system_critical.set()
        gone = subprocess.Popen(["true"])
        gone.wait()
        self.assertFalse(ai.handle_monitored_app(gone.pid, "c", "f", "App", "app.id"))
        self.assertTrue(ai.app_pending_queue.empty())
        self.update_app_status.assert_not_called()

    def test_a_failure_does_not_leave_the_task_stopped(self):
        ai = _intercept()
        ai._system_critical.set()
        p = _spawn_stopped()
        self.addCleanup(_reap, p)
        self.update_app_status.side_effect = RuntimeError("db down")
        self.assertFalse(ai.handle_monitored_app(p.pid, "c", "f", "App", "app.id"))
        time.sleep(0.1)
        self.assertNotEqual(_state(p.pid), "T")


class _Captured:
    """Stand-in for the module logger that keeps the formatted INFO+ lines."""

    def __init__(self):
        self.lines = []

    def _add(self, msg, *args, **kwargs):
        self.lines.append(msg % args if args else msg)

    info = warning = error = _add

    def debug(self, *args, **kwargs):
        pass

    @property
    def text(self):
        return "\n".join(self.lines)


class DiagnosticLogTests(unittest.TestCase):
    """The log lines used to see why an app was, or was not, recognised."""

    def test_a_launch_that_looks_like_a_controlled_app_but_does_not_match_is_named(self):
        ai = _intercept()
        ai._near_miss_tokens = {"heliconsearch": "Helicon"}
        ai._app_executables = {"Helicon": ["HeliconSearch_a"]}
        log = _Captured()
        with mock.patch.object(ai, "_read_proc_cmdline", return_value=["/opt/x/HeliconSearch_agent", "-v"]), \
                mock.patch.object(ai_mod, "logger", log):
            ai._log_possible_miss(10, "agent")
            ai._log_possible_miss(10, "agent")  # rate-limited: said once
        text = log.text
        self.assertEqual(text.count("Possible missed launch"), 1)
        self.assertIn("Helicon", text)
        self.assertIn("HeliconSearch_a", text)

    def test_an_unrelated_exec_logs_nothing(self):
        ai = _intercept()
        ai._near_miss_tokens = {"heliconsearch": "Helicon"}
        log = _Captured()
        with mock.patch.object(ai, "_read_proc_cmdline", return_value=["ls", "-l"]), \
                mock.patch.object(ai_mod, "logger", log):
            ai._log_possible_miss(10, "ls")
        self.assertEqual(log.lines, [])

    def test_the_hold_list_says_why_an_app_is_left_out(self):
        ai = _intercept()
        ai.monitored_apps = {"Vip", "Plain"}
        ai._app_map_index = {"vip": {"priority": "critical"}, "plain": {"priority": "low"}}
        log = _Captured()
        with mock.patch.object(ai_mod, "logger", log):
            ai._sync_hold_map({"Vip": ["vipd"], "Plain": ["plaind"]}, {})
        text = log.text
        self.assertIn("plaind", text)
        self.assertIn("Vip: critical priority", text)

    def test_the_launch_decision_is_logged(self):
        ai = LaunchEventTests()._ai()
        ai._system_critical.set()
        log = _Captured()
        with mock.patch.object(ai_mod, "logger", log):
            ai._handle_launch_event(4242, "c", "f", "App", kernel_held=True)
        text = log.text
        self.assertIn("Launch decision", text)
        self.assertIn("stopped in the kernel at exec", text)


class LaunchEventTests(unittest.TestCase):
    def _ai(self, priority="low"):
        ai = _intercept()
        ai._app_map_index = {"app": {"app_id": "app.id", "priority": priority, "cmdline": ""}}
        ai.handle_monitored_app = mock.Mock(return_value=True)
        return ai

    def test_a_kernel_held_task_is_not_signalled_again(self):
        ai = self._ai()
        ai._system_critical.set()
        with mock.patch.object(ai_mod.os, "kill") as kill:
            owned = ai._handle_launch_event(4242, "c", "f", "App", kernel_held=True)
        kill.assert_not_called()
        ai.handle_monitored_app.assert_called_once()
        self.assertTrue(owned)

    def test_a_user_space_hold_still_stops_the_task_itself(self):
        ai = self._ai()
        ai._system_critical.set()
        with mock.patch.object(ai_mod.os, "kill") as kill:
            ai._handle_launch_event(4242, "c", "f", "App")
        kill.assert_called_once_with(4242, signal.SIGSTOP)

    def test_a_kernel_held_task_goes_through_the_recovery_check(self):
        # The gate was armed when the kernel stopped it, but the system is fine now:
        # handle_monitored_app is what resumes it, so it must be consulted.
        ai = self._ai()
        ai._handle_launch_event(4242, "c", "f", "App", kernel_held=True)
        ai.handle_monitored_app.assert_called_once()

    def test_a_critical_app_is_never_owned(self):
        ai = self._ai("critical")
        with mock.patch.object(ai_mod.app_utils, "adjust_oom_priority"), \
                mock.patch.object(ai_mod.app_utils, "callback_manager"):
            owned = ai._handle_launch_event(4242, "c", "f", "App", kernel_held=True)
        self.assertFalse(owned)  # so the caller releases it
        ai.handle_monitored_app.assert_not_called()


if __name__ == "__main__":
    unittest.main()
