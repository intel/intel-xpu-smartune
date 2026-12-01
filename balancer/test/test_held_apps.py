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

        b._drain_pending_app_queue(state)

        time.sleep(0.1)
        self.assertNotEqual(_state(live.pid), "T")
        self.app_utils.update_app_status.assert_called_once_with("live.id", "running")
        state.reset.assert_called_once_with()
        self.assertTrue(b.app_priority_queue.empty())

    def test_drain_does_not_resume_a_recycled_pid(self):
        b = self._balancer()
        other = _spawn_stopped()  # holds the pid the entry claims, but is not that process
        self.addCleanup(_reap, other)
        b.app_priority_queue.put((_entry(other, start_time=1), 10))
        state = mock.Mock()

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
        b._drain_pending_app_queue(state)
        state.reset.assert_called_once_with()

    def test_drain_survives_a_process_that_dies_before_the_signal(self):
        b = self._balancer()
        p = _spawn_stopped()
        self.addCleanup(_reap, p)
        b.app_priority_queue.put((_entry(p), 10))
        state = mock.Mock()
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
