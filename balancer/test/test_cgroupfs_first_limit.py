# Copyright (c) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""Passive limits write cpu.max / memory.high directly, then sync systemd.

The user systemd bus times out under exactly the pressure that triggers a limit,
so the cap must not wait on it.  systemd is still told afterwards: it replays
the values it remembers on daemon-reload and would otherwise undo the write.

Run: python3 -m unittest discover -s balancer/test -p test_cgroupfs_first_limit.py
"""

import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_BALANCER_ROOT = os.path.join(_REPO_ROOT, "balancer")
for _p in (_REPO_ROOT, _BALANCER_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_logger_module = types.ModuleType("utils.logger")
_test_logger = logging.getLogger("test_cgroupfs_first_limit")
_logger_module.logger = _test_logger
_logger_module.get_logger = lambda name=None: _test_logger
_logger_module.current_log_context = lambda: {}
sys.modules["utils.logger"] = _logger_module


def _stub(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


_stub("psutil")
_stub("utils.app_utils", write_cgroup_file=lambda *a, **k: None)
_stub("utils.self_guard", is_protected=lambda *_: False)
_stub("config.config", b_config=types.SimpleNamespace(cgroup_mount="/sys/fs/cgroup", vendor="generic"))

from controller import controller as controller_mod  # noqa: E402
from controller.controller import Controller  # noqa: E402

UNIT = "app-demo.scope"


def _plain_write(content, target, nonblock=False):
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(f"{content}\n")


class CgroupfsFirstTest(unittest.TestCase):
    CPUS = 4

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.realpath(self._tmp.name)
        self.slice = os.path.join(self.root, "user.slice")
        self.cg = os.path.join(self.slice, UNIT)
        os.makedirs(self.cg)
        for directory in (self.root, self.slice):
            with open(os.path.join(directory, "cgroup.subtree_control"), "w") as h:
                h.write("cpu memory\n")
        with open(os.path.join(self.cg, "cpu.max"), "w") as h:
            h.write("max 100000\n")
        with open(os.path.join(self.cg, "memory.high"), "w") as h:
            h.write("max\n")

        c = Controller.__new__(Controller)
        c.config = types.SimpleNamespace(cgroup_mount=self.root, vendor="generic")
        c.cgroup_mount = self.root
        c.cpus = self.CPUS
        c.uid = "1000"
        c._sync_lock = threading.Lock()
        c._sync_gen = {}
        c._reclaim_done = {}
        c.get_user_scopes = lambda: [UNIT]
        c.get_app_services = lambda: []
        c._SYNC_ROUND_DELAY = 0.01
        self.c = c

        for patcher in (
            mock.patch.object(controller_mod.app_utils, "write_cgroup_file", _plain_write, create=True),
            mock.patch.object(controller_mod.app_utils, "get_dbus_address", lambda uid: "unix:path=/x", create=True),
            mock.patch.object(Controller, "_resolve_session_user", lambda self: "nas", create=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _read(self, name):
        with open(os.path.join(self.cg, name)) as handle:
            return handle.read().strip()

    def _wait_for_sync(self):
        for thread in threading.enumerate():
            if thread.name.startswith("systemd-sync-"):
                thread.join(timeout=5)

    @staticmethod
    def _failing_systemctl(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd, "", "Connection timed out")

    @staticmethod
    def _ok_systemctl(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def test_direct_write_does_not_wait_for_systemctl(self):
        release = threading.Event()
        called = threading.Event()

        def hang(cmd, **kwargs):
            called.set()
            release.wait(5)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(Controller, "_run_systemctl", side_effect=hang):
            ok = self.c._set_resource_quota(UNIT, cpu_quota=30, mem_high=512, prefer_cgroupfs=True)
            # Returned (and the cap is in force) while systemctl is still blocked.
            self.assertTrue(ok)
            self.assertEqual(self._read("cpu.max"), "120000 100000")      # 30% * 4 cpus
            self.assertEqual(self._read("memory.high"), str(512 * 1024 * 1024))
            called.wait(2)
            release.set()
            self._wait_for_sync()

    def test_systemd_is_synced_with_a_short_timeout(self):
        calls = []

        def ok(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(Controller, "_run_systemctl", side_effect=ok):
            self.assertTrue(self.c._set_resource_quota(UNIT, cpu_quota=30, mem_high=512, prefer_cgroupfs=True))
            self._wait_for_sync()
        self.assertEqual(len(calls), 1)
        cmd, kwargs = calls[0]
        self.assertIn("CPUQuota=120%", cmd)
        self.assertIn("MemoryHigh=512M", cmd)
        self.assertLessEqual(kwargs["timeout"], 5)

    def test_sync_waits_for_the_memory_reclaim_to_finish(self):
        """While the kernel is still reclaiming for memory.high, systemd must not be asked
        to write the same value: it would run that reclaim in its own main loop and stall
        every other systemctl call (measured: 14 s for an unrelated unit)."""
        release = threading.Event()
        order = []

        def write(content, target):
            _plain_write(content, target)
            if os.path.basename(target) == "memory.high":
                release.wait(5)
                order.append("reclaim finished")

        def run(cmd, **kwargs):
            order.append("systemctl")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        self.c._MEMORY_HIGH_WAIT = 0.05
        with mock.patch.object(controller_mod.app_utils, "write_cgroup_file", write), \
                mock.patch.object(Controller, "_run_systemctl", side_effect=run):
            self.assertTrue(self.c._set_resource_quota(UNIT, cpu_quota=30, mem_high=512, prefer_cgroupfs=True))
            self.assertTrue(self.c.reclaim_in_progress())
            time.sleep(0.3)
            self.assertEqual(order, [])                       # systemctl has not been called
            release.set()
            self._wait_for_sync()
        self.assertEqual(order, ["reclaim finished", "systemctl"])
        self.assertFalse(self.c.reclaim_in_progress())

    def test_sync_failure_keeps_the_cap_and_gives_up_quietly(self):
        with mock.patch.object(Controller, "_run_systemctl", side_effect=self._failing_systemctl), \
                mock.patch.object(controller_mod.time, "sleep"), \
                mock.patch.object(controller_mod, "logger") as log:
            self.assertTrue(self.c._set_resource_quota(UNIT, cpu_quota=30, mem_high=512, prefer_cgroupfs=True))
            self._wait_for_sync()
        self.assertEqual(self._read("cpu.max"), "120000 100000")
        log.error.assert_not_called()                          # the cap is in force: not an error

    def test_memory_high_reclaim_does_not_block_the_caller(self):
        # A memory.high write reclaims in the writer until the cgroup is under the
        # limit -- measured 10 s per 2 GB, minutes for a big hog.  That reclaim must
        # still happen (it ends the critical pressure), but not on the caller's thread.
        release = threading.Event()
        writers = {}

        def write(content, target):
            _plain_write(content, target)                 # the kernel stores the limit first
            if os.path.basename(target) == "memory.high":
                writers["thread"] = threading.current_thread()
                release.wait(5)                           # ...then reclaims for a long time

        self.c._MEMORY_HIGH_WAIT = 0.05
        result = {}
        with mock.patch.object(controller_mod.app_utils, "write_cgroup_file", write), \
                mock.patch.object(Controller, "_run_systemctl", side_effect=self._ok_systemctl):
            def call():
                result["ok"] = self.c._set_resource_quota(UNIT, cpu_quota=30, mem_high=512, prefer_cgroupfs=True)
            caller = threading.Thread(target=call)
            caller.start()
            caller.join(3)
            returned_while_reclaiming = not caller.is_alive() and not release.is_set()
            release.set()
            self._wait_for_sync()
        self.assertTrue(returned_while_reclaiming)
        self.assertTrue(result["ok"])
        self.assertIsNot(writers["thread"], caller)       # the reclaim ran on its own thread
        self.assertEqual(self._read("memory.high"), str(512 * 1024 * 1024))

    def test_the_caller_returns_as_soon_as_the_limit_reads_back_not_after_a_fixed_wait(self):
        """The kernel stores memory.high before it reclaims, so the wait is milliseconds.  The
        fixed wait used to cost every limit a full second; here the reclaim keeps running for
        5 s and the caller must still be back in a fraction of the (default 1 s) upper bound."""
        release = threading.Event()

        def write(content, target):
            _plain_write(content, target)
            if os.path.basename(target) == "memory.high":
                release.wait(5)

        self.assertEqual(self.c._MEMORY_HIGH_WAIT, 1.0)
        with mock.patch.object(controller_mod.app_utils, "write_cgroup_file", write), \
                mock.patch.object(Controller, "_run_systemctl", side_effect=self._ok_systemctl):
            started = time.monotonic()
            ok = self.c._set_resource_quota(UNIT, cpu_quota=30, mem_high=512, prefer_cgroupfs=True)
            elapsed = time.monotonic() - started
            release.set()
            self._wait_for_sync()
        self.assertTrue(ok)
        self.assertLess(elapsed, 0.5)

    def test_two_reclaims_on_one_unit_are_both_tracked(self):
        first, second = threading.Event(), threading.Event()
        with self.c._sync_lock:
            self.c._reclaim_done[UNIT] = [first, second]
        self.assertTrue(self.c.reclaim_in_progress())
        second.set()
        self.assertTrue(self.c.reclaim_in_progress())       # the first is still reclaiming
        first.set()
        self.assertFalse(self.c.reclaim_in_progress())
        self.assertEqual(self.c._reclaim_done, {})          # and nothing is left behind

    def test_manual_path_is_unchanged(self):
        calls = []

        def ok(cmd, **kwargs):
            calls.append(kwargs)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(Controller, "_run_systemctl", side_effect=ok), \
                mock.patch.object(Controller, "_apply_via_cgroupfs") as direct:
            self.c._set_resource_quota(UNIT, cpu_quota=30, mem_high=512)
            direct.assert_not_called()
        self.assertEqual(len(calls), 1)            # synchronous systemctl, as before
        self.assertIsNone(calls[0]["timeout"])      # and no new timeout

    def test_restore_that_systemd_did_not_apply_is_finished_directly(self):
        """After a direct limit whose systemd sync had not run yet, `CPUQuota=` writes nothing
        (systemd believes no cap is set).  Reproduced on a real scope: restore returned True
        with cpu.max still capped.  The leftover cap must be lifted, and only the leftover one."""
        with open(os.path.join(self.cg, "cpu.max"), "w") as h:
            h.write("120000 100000\n")                       # still capped after the "successful" systemctl
        with mock.patch.object(Controller, "_run_systemctl", side_effect=self._ok_systemctl):
            self.assertTrue(self.c._set_resource_quota(UNIT, is_restore=True))
        self.assertEqual(self._read("cpu.max"), "max 100000")
        self.assertEqual(self._read("memory.high"), "max")

    def test_a_restore_that_systemd_applied_is_not_touched(self):
        writes = []

        def write(content, target):
            writes.append(target)
            _plain_write(content, target)

        with mock.patch.object(controller_mod.app_utils, "write_cgroup_file", write), \
                mock.patch.object(Controller, "_run_systemctl", side_effect=self._ok_systemctl):
            self.assertTrue(self.c._set_resource_quota(UNIT, is_restore=True))
        self.assertEqual(writes, [])                        # already cleared: nothing to repair

    def test_a_unit_that_is_already_gone_is_a_finished_restore_not_an_error(self):
        """The scope can vanish between the existence check and systemctl: 'Unit … not found'
        is retried three times and logged as an ERROR although there is nothing left to restore."""
        calls = []

        def gone(cmd, **kwargs):
            calls.append(1)
            raise subprocess.CalledProcessError(1, cmd, "", f"Failed to set unit properties on {UNIT}: Unit {UNIT} not found.")

        with mock.patch.object(Controller, "_run_systemctl", side_effect=gone), \
                mock.patch.object(controller_mod, "logger") as log:
            self.assertTrue(self.c._set_resource_quota(UNIT, is_restore=True))
        self.assertEqual(len(calls), 1)                     # no retries
        log.error.assert_not_called()

    def test_a_unit_that_is_gone_is_not_retried_when_limiting_either(self):
        calls = []

        def gone(cmd, **kwargs):
            calls.append(1)
            raise subprocess.CalledProcessError(1, cmd, "", f"Unit {UNIT} not found.")

        with mock.patch.object(Controller, "_run_systemctl", side_effect=gone):
            self.assertFalse(self.c._set_resource_quota(UNIT, cpu_quota=30, mem_high=512))
        self.assertEqual(len(calls), 1)

    def test_other_systemctl_failures_are_still_retried(self):
        calls = []

        def busy(cmd, **kwargs):
            calls.append(1)
            raise subprocess.CalledProcessError(1, cmd, "", "Connection timed out")

        with mock.patch.object(Controller, "_run_systemctl", side_effect=busy), \
                mock.patch.object(controller_mod.time, "sleep"):
            self.assertFalse(self.c._set_resource_quota(UNIT, cpu_quota=30, mem_high=512))
        self.assertEqual(len(calls), 3)

    def test_restore_never_goes_direct(self):
        with mock.patch.object(Controller, "_run_systemctl",
                               return_value=subprocess.CompletedProcess([], 0, "", "")), \
                mock.patch.object(Controller, "_apply_via_cgroupfs") as direct:
            self.c._set_resource_quota(UNIT, is_restore=True, prefer_cgroupfs=True)
            direct.assert_not_called()

    def test_write_failure_falls_back_to_systemctl(self):
        def boom(content, target):
            raise PermissionError("denied")

        calls = []

        def run(cmd, **kwargs):
            calls.append(kwargs)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(controller_mod.app_utils, "write_cgroup_file", boom), \
                mock.patch.object(Controller, "_run_systemctl", side_effect=run):
            self.assertTrue(self.c._set_resource_quota(UNIT, cpu_quota=30, mem_high=512, prefer_cgroupfs=True))
        self.assertEqual(len(calls), 1)
        self.assertLessEqual(calls[0]["timeout"], 5)

    def test_fallback_tries_systemctl_twice_then_fails(self):
        def boom(content, target):
            raise PermissionError("denied")

        calls = []

        def run(cmd, **kwargs):
            calls.append(kwargs)
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        with mock.patch.object(controller_mod.app_utils, "write_cgroup_file", boom), \
                mock.patch.object(controller_mod.time, "sleep"), \
                mock.patch.object(Controller, "_run_systemctl", side_effect=run):
            self.assertFalse(self.c._set_resource_quota(UNIT, cpu_quota=30, mem_high=512, prefer_cgroupfs=True))
        self.assertEqual(len(calls), 2)

    def test_value_that_does_not_read_back_falls_back(self):
        calls = []
        with mock.patch.object(controller_mod.app_utils, "write_cgroup_file", lambda *a, **k: None), \
                mock.patch.object(controller_mod.time, "sleep"), \
                mock.patch.object(Controller, "_run_systemctl",
                                  side_effect=lambda cmd, **k: calls.append(k) or
                                  subprocess.CompletedProcess(cmd, 0, "", "")):
            self.c._set_resource_quota(UNIT, cpu_quota=30, mem_high=512, prefer_cgroupfs=True)
        self.assertTrue(calls)

    def test_missing_cpu_max_enables_the_controller_then_writes(self):
        os.remove(os.path.join(self.cg, "cpu.max"))
        for directory in (self.root, self.slice):
            with open(os.path.join(directory, "cgroup.subtree_control"), "w") as h:
                h.write("memory\n")
        written = []

        def write(content, target):
            written.append((content, os.path.relpath(target, self.root)))
            if content == "+cpu" and target.startswith(self.slice):
                _plain_write("max 100000", os.path.join(self.cg, "cpu.max"))
            else:
                _plain_write(content, target)

        with mock.patch.object(controller_mod.app_utils, "write_cgroup_file", write), \
                mock.patch.object(Controller, "_run_systemctl", side_effect=self._ok_systemctl):
            self.assertTrue(self.c._set_resource_quota(UNIT, cpu_quota=25, mem_high=100, prefer_cgroupfs=True))
            self._wait_for_sync()
        enables = [w for w in written if w[0] == "+cpu"]
        self.assertEqual([p for _, p in enables], ["cgroup.subtree_control", "user.slice/cgroup.subtree_control"])
        self.assertEqual(self._read("cpu.max"), "100000 100000")

    def test_controller_that_cannot_be_enabled_falls_back(self):
        os.remove(os.path.join(self.cg, "cpu.max"))

        def write(content, target):
            if content.startswith("+"):
                raise OSError(16, "busy")
            _plain_write(content, target)

        calls = []
        with mock.patch.object(controller_mod.app_utils, "write_cgroup_file", write), \
                mock.patch.object(Controller, "_run_systemctl",
                                  side_effect=lambda cmd, **k: calls.append(k) or
                                  subprocess.CompletedProcess(cmd, 0, "", "")):
            self.c._set_resource_quota(UNIT, cpu_quota=25, mem_high=100, prefer_cgroupfs=True)
        self.assertTrue(calls)

    def test_timeout_kills_the_whole_process_tree_not_just_sudo(self):
        """subprocess.run(timeout=) kills only its direct child -- the sudo -- and leaves
        the systemctl under it queued on a busy systemd.  Exercised for real: a shell that
        starts a long sleep, the way sudo starts systemctl."""
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            Controller._run_systemctl(["sh", "-c", "sleep 47 & wait"], env=None, timeout=0.5)
        self.assertLess(time.monotonic() - started, 5)
        survivors = ["?"]
        for _ in range(20):                      # the kill is asynchronous: allow it a moment
            survivors = subprocess.run(["pgrep", "-x", "-f", "sleep 47"],
                                       capture_output=True, text=True).stdout.split()
            if not survivors:
                break
            time.sleep(0.1)
        self.assertEqual(survivors, [])

    def test_no_timeout_is_the_plain_blocking_run(self):
        result = Controller._run_systemctl(["sh", "-c", "echo hi"], env=None, timeout=None)
        self.assertEqual(result.stdout.strip(), "hi")
        with self.assertRaises(subprocess.CalledProcessError):
            Controller._run_systemctl(["sh", "-c", "exit 3"], env=None, timeout=None)
        with self.assertRaises(subprocess.CalledProcessError):
            Controller._run_systemctl(["sh", "-c", "exit 3"], env=None, timeout=5)

    def test_newer_change_retires_a_pending_sync(self):
        gen = {}
        self.c._schedule_systemd_sync  # exists
        with mock.patch.object(controller_mod.threading, "Thread"):   # do not actually run
            self.c._schedule_systemd_sync(UNIT, UNIT, 30, 512, None)
        old = self.c._sync_gen[UNIT]
        self.assertFalse(self.c._sync_is_stale(UNIT, old))
        with mock.patch.object(Controller, "_run_systemctl",
                               return_value=subprocess.CompletedProcess([], 0, "", "")):
            self.c._set_resource_quota(UNIT, is_restore=True)     # e.g. a restore
        self.assertTrue(self.c._sync_is_stale(UNIT, old))


if __name__ == "__main__":
    unittest.main()
