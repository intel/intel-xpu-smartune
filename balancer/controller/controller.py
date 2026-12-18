# Copyright (c) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

import os
import pwd
import re
import signal
import subprocess # nosec
import threading
import time
from subprocess import check_output # nosec
from typing import Optional

from utils.logger import get_logger
logger = get_logger(__name__)
from utils import app_utils, self_guard
from config.config import b_config

class Controller:
    def __init__(self):
        self.config = b_config
        self.cgroup_mount = self.config.cgroup_mount
        self.cpus = os.cpu_count()
        self.uid = self.get_uid()
        # Background systemd syncs after a direct cgroupfs write, see
        # _schedule_systemd_sync.  The generation per unit lets a later change
        # (or a newer sync) retire a sync that is still waiting on D-Bus.
        self._sync_lock = threading.Lock()
        self._sync_gen = {}
        # unit -> Events, each set when one memory.high write (kernel reclaim included) is done.
        # A list, not one Event: a second write to the same unit must not hide the first, which
        # may still be reclaiming.  Finished ones are pruned on every access.
        self._reclaim_done = {}

    def get_uid(self):
        slices_cmd = ["systemctl", "list-units", "--type=slice", "user-*.slice", "--no-legend"]
        try:
            output = check_output(slices_cmd, universal_newlines=True)
            
            for line in output.splitlines():
                import re
                match = re.search(r'(user-\d+\.slice)', line)
                if match:
                    return match.group(1).replace('user-', '').replace('.slice', '')
        except Exception as exc:
            logger.warning("Failed to resolve user slice UID: %s", exc)
        return ""

    def find_cgroup_dir(self, cgroup_id: str) -> Optional[str]:
        """Absolute cgroup v2 directory for *cgroup_id*, or None.

        The unit name alone does not determine the path -- a scope can sit under
        system.slice, user.slice/user-N.slice/user@N.service/app.slice, or a
        vendor slice -- so the tree is searched rather than guessed.
        """
        if not cgroup_id or not re.fullmatch(r"[A-Za-z0-9._@:-]+", cgroup_id):
            logger.warning(f"Rejecting invalid cgroup id for lookup: {cgroup_id!r}")
            return None
        for root, directories, _ in os.walk(self.cgroup_mount):
            if cgroup_id in directories:
                return os.path.join(root, cgroup_id)
        return None

    def read_applied_limits(self, cgroup_id: str) -> Optional[dict]:
        """The CPU and memory caps actually in force, read from cgroupfs.

        This is the only honest source.  ``systemctl show`` reports systemd's
        idea of the unit's properties, which stays stale when anything writes
        the cgroup files directly -- the drift is then invisible precisely
        because the property still reads back the value systemd last set.

        The two channels are read independently -- each in its own ``try``, so
        an expected ENOENT on one cannot discard a good reading from the other
        and leave a restore silently unverified.  ``cpu.max`` is absent whenever
        no unit under the parent slice carries a ``CPUQuota=``: systemd adds
        ``+cpu`` to the ancestors' ``cgroup.subtree_control`` on demand and
        drops it on restore, so ENOENT there is the normal cleared state.
        """
        path = self.find_cgroup_dir(cgroup_id)
        if not path:
            return None
        applied = {"path": path, "cpu_present": False, "memory_present": False,
                   "cpu_quota_usec": None, "cpu_period_usec": 100000,
                   "memory_high_bytes": None}
        try:
            with open(os.path.join(path, "cpu.max"), encoding="utf-8") as handle:
                parts = handle.read().split()
            applied["cpu_quota_usec"] = None if parts[0] == "max" else int(parts[0])
            applied["cpu_period_usec"] = int(parts[1]) if len(parts) > 1 else 100000
            applied["cpu_present"] = True
        except FileNotFoundError:
            pass  # cpu controller not delegated here; see the docstring.
        except (OSError, IndexError, ValueError) as exc:
            logger.debug(f"Cannot read cpu.max for {cgroup_id}: {exc}")
        try:
            with open(os.path.join(path, "memory.high"), encoding="utf-8") as handle:
                raw = handle.read().strip()
            applied["memory_high_bytes"] = None if raw == "max" else int(raw)
            applied["memory_present"] = True
        except FileNotFoundError:
            pass  # memory controller not delegated here.
        except (OSError, ValueError) as exc:
            logger.debug(f"Cannot read memory.high for {cgroup_id}: {exc}")
        return applied

    def verify_applied_limits(self, cgroup_id: str, cpu_quota: Optional[int],
                              mem_high: Optional[int], is_restore: bool,
                              attempts: int = 5, delay: float = 0.1) -> Optional[dict]:
        """Confirm in cgroupfs that the caps we just asked for are really there.

        ``systemctl set-property`` returns once systemd has accepted the
        property, not once the kernel file has been written, so the read is
        retried for a short window before any drift is believed.

        Returns ``{"ok": bool, ...}``, or None when the cgroup directory itself
        could not be found -- which is not a mismatch, only an unknown.  A
        channel whose interface file is absent counts as *cleared*: that is
        exactly the state a restore is supposed to produce, so restores verify
        like any other write instead of being waved through as unknown.
        """
        # systemd expresses CPUQuota as a percentage of one CPU's period; the
        # caller's cpu_quota is a share of the whole machine, which is how it
        # was scaled by self.cpus on the way in.
        expected_cpu = None
        if not is_restore and cpu_quota is not None:
            expected_cpu = cpu_quota * self.cpus
        expected_mem = None
        if not is_restore and mem_high is not None:
            expected_mem = int(mem_high) * 1024 * 1024

        applied = None
        for attempt in range(attempts):
            applied = self.read_applied_limits(cgroup_id)
            if applied is None:
                return None
            period = applied.get("cpu_period_usec") or 100000
            # An absent interface file means the controller is not delegated
            # here, which for our purposes is the same as "no cap in force".
            cpu_capped = applied["cpu_present"] and applied["cpu_quota_usec"] is not None
            mem_capped = applied["memory_present"] and applied["memory_high_bytes"] is not None

            if expected_cpu is None:
                cpu_ok = not cpu_capped
            elif cpu_capped:
                want = period * expected_cpu / 100.0
                # One percent of the period absorbs systemd's own rounding
                # without hiding a real "we asked for 40% and got 90%".
                cpu_ok = abs(applied["cpu_quota_usec"] - want) <= period * 0.01
            else:
                cpu_ok = False

            if expected_mem is None:
                mem_ok = not mem_capped
            elif mem_capped:
                # The kernel rounds memory.high down to a page multiple.
                mem_ok = abs(applied["memory_high_bytes"] - expected_mem) <= 4096
            else:
                mem_ok = False

            if cpu_ok and mem_ok:
                return {"ok": True, **applied}
            if attempt < attempts - 1:
                time.sleep(delay)

        result = {"ok": False, "expected_cpu_pct": expected_cpu,
                  "expected_memory_high_bytes": expected_mem, **(applied or {})}

        def _seen(present_key: str, value_key: str) -> str:
            if not applied:
                return "?"
            if not applied.get(present_key):
                # Say which it is: a missing file indicts the delegation chain
                # (cgroup.subtree_control), a literal "max" indicts the write.
                return "absent (controller not delegated)"
            value = applied.get(value_key)
            return "max" if value is None else str(value)

        logger.warning(
            "Limit verification failed for %s: expected cpu=%s%% mem=%s, "
            "cgroupfs reports cpu.max=%s memory.high=%s (%s)",
            cgroup_id,
            "cleared" if expected_cpu is None else expected_cpu,
            "cleared" if expected_mem is None else f"{expected_mem // (1024 * 1024)}M",
            _seen("cpu_present", "cpu_quota_usec"),
            _seen("memory_present", "memory_high_bytes"),
            applied.get("path") if applied else "unknown path",
        )
        return result

    def inspect_cgroup_limits(self, cgroup_id: str) -> dict:
        """Read active v2 resource limits for one systemd cgroup."""
        if not cgroup_id or not re.fullmatch(r"[A-Za-z0-9._@:-]+", cgroup_id):
            return {"available": False, "resources": []}
        for root, directories, _ in os.walk(self.cgroup_mount):
            if cgroup_id not in directories:
                continue
            path = os.path.join(root, cgroup_id)
            try:
                with open(os.path.join(path, "cpu.max"), encoding="utf-8") as handle:
                    cpu_limited = handle.read().split()[0] != "max"
                with open(os.path.join(path, "memory.high"), encoding="utf-8") as handle:
                    memory_limited = handle.read().strip() != "max"
                with open(os.path.join(path, "io.max"), encoding="utf-8") as handle:
                    io_limited = any(
                        value != "max"
                        for line in handle
                        for field in line.split()[1:]
                        if field.split("=", 1)[0] in {"rbps", "wbps", "riops", "wiops"}
                        for value in [field.split("=", 1)[1]]
                    )
            except (OSError, IndexError):
                return {"available": False, "resources": []}
            resources = []
            if cpu_limited:
                resources.append("cpu")
            if memory_limited:
                resources.append("memory")
            if io_limited:
                resources.append("disk_io")
            return {"available": True, "resources": resources}
        return {"available": True, "resources": []}

    def get_cpu_max(self):
        cpu_max = None
        path = f"/sys/fs/cgroup/user.slice/user-{self.uid}.slice/cpu.max"
        cmd = ["cat", path]

        try:
            result = check_output(cmd, universal_newlines=True).splitlines()
            if result:
                parts = result[0].split()
                if len(parts) >= 2:
                    cpu_max = parts[1]
        except Exception as e:
            logger.error(f"read cpu.max failed: {e}")

        return cpu_max

    def get_user_scopes(self):
        try:
            path = '/sys/fs/cgroup/user.slice/user-%s.slice/' % self.uid
            result = subprocess.run(['find', path, '-maxdepth', '1', '-type', 'd'],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)

            scopes = [line.replace(path, '') for line in result.stdout.splitlines()
                                                 if line.strip() and line.replace(path, '')
                                                                 and not line.endswith('user-%s.slice' % self.uid)
                                                                 and not line.endswith('user@%s.service' % self.uid)]

            return scopes

        except subprocess.CalledProcessError as e:
            logger.error(f"Error running get_user_scopes(): {e.stderr}")
            return []
        except Exception as e:
            logger.error(f"An unexpected error occurred: {str(e)}")
            return []

    def get_app_services1(self):
        try:
            path = '/sys/fs/cgroup/user.slice/user-%s.slice/user@%s.service/app.slice/' % (self.uid, self.uid)
            result = subprocess.run(['find', path, '-maxdepth', '1', '-type', 'd'],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)

            apps = [line.replace(path, '') for line in result.stdout.splitlines()
                                               if line.strip() and line.replace(path, '')
                                                               and not line.endswith('app.slice')]

            return apps

        except subprocess.CalledProcessError as e:
            logger.error(f"Error running get_app_services(): {e.stderr}")
            return []
        except Exception as e:
            logger.error(f"An unexpected error occurred: {str(e)}")
            return []

    def get_app_services(self):
        apps = []
        try:
            possible_paths = [
                f'/sys/fs/cgroup/user.slice/user-{self.uid}.slice/user@{self.uid}.service/app.slice/',
                f'/sys/fs/cgroup/system.slice/'
            ]

            for path in possible_paths:
                try:
                    result = subprocess.run(
                        ['find', path, '-maxdepth', '1', '-type', 'd'],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        check=True
                    )

                    path_apps = [
                        line.replace(path, '')
                        for line in result.stdout.splitlines()
                        if line.strip()
                           and line.replace(path, '')
                           and not line.endswith('app.slice')
                    ]

                    apps.extend(path_apps)

                except subprocess.CalledProcessError:
                    continue
                except Exception as e:
                    logger.error(f"Unexpected error processing path {path}: {str(e)}")
                    continue

            return list(set(apps))

        except Exception as e:
            logger.error(f"An error occurred in get_app_services(): {str(e)}")
            return []

    def restore_cpu_throttle(self):
        scopes = self.get_user_scopes()
        services = self.get_app_services()

        logger.debug(f"restore_cpu_throttle scopes = {scopes}, services = {services}")
        for scope in scopes:
            # smartune runs as root; system scopes need no sudo.
            cmd = ['systemctl', 'set-property', '--runtime', '%s' % scope, 'CPUQuota=100%']
            result = subprocess.run(cmd,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)

        for service in services:
            result = subprocess.run(['systemctl', '--user', 'set-property', '--runtime', '%s' % service, 'CPUQuota=100%'],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)


    def high_cpu_throttle(self):
        scopes = self.get_user_scopes()
        services = self.get_app_services()

        logger.debug(f"high_cpu_throttle scopes = {scopes}, services = {services}")
        for scope in scopes:
            # smartune runs as root; system scopes need no sudo.
            result = subprocess.run(['systemctl', 'set-property', '--runtime', '%s' % scope, 'CPUQuota=60%'],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)

        for service in services:
            result = subprocess.run(['systemctl', '--user', 'set-property', '--runtime', '%s' % service, 'CPUQuota=60%'],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)

    def _resolve_session_user(self) -> Optional[str]:
        """Return the desktop user whose ``systemd --user`` session we target.

        Under interactive ``sudo -E`` startup, ``SUDO_USER`` names the invoking
        user.  Under the systemd service (``User=root``, no controlling tty)
        ``SUDO_USER`` is unset and ``os.getlogin()`` raises ``OSError``, so fall
        back to the owner of an active ``/run/user/<uid>`` runtime directory,
        skipping root's own.  Returns ``None`` when no desktop session is found.
        """
        user = os.getenv('SUDO_USER')
        if user:
            return user
        try:
            return os.getlogin()
        except OSError:
            pass
        try:
            for entry in sorted(os.listdir('/run/user')):
                if entry.isdigit() and int(entry) != 0:
                    return pwd.getpwuid(int(entry)).pw_name
        except (OSError, KeyError):
            pass
        return None

    def _resolve_process_unit(self, app_id: str):
        """Resolve a bare process name to the systemd unit it actually runs in.

        A process started directly from a shell (e.g. ``optimum-cli``) is not a
        systemd unit of its own; it lives inside its login session's scope
        (``session-N.scope`` under user.slice) or a service under system.slice.
        ``systemctl set-property`` needs that real unit name -- passing the bare
        process name makes systemctl assume a ``<name>.service`` that does not
        exist ("Unit optimum-cli.service not found").

        Note: session scopes are shared by every process in that login session,
        so limiting one affects the whole session -- this is the accepted
        trade-off for controlling a plain, non-unit process.

        Returns ``(unit_name, unit_type)`` or ``(None, None)`` when no running
        process/controllable unit can be found.
        """
        pids = app_utils.get_app_processes(app_id)
        if not pids:
            logger.warning(f"No running process found for {app_id}; cannot resolve a systemd unit")
            return None, None

        cgroup_path, _ = app_utils.dominant_cgroup_by_pids(pids)
        if not cgroup_path:
            logger.warning(f"Cannot resolve cgroup for {app_id} (pids={pids})")
            return None, None

        unit_name = os.path.basename(cgroup_path.rstrip('/'))
        if not (unit_name.endswith('.scope') or unit_name.endswith('.service')):
            logger.warning(
                f"Process {app_id} lives in '{cgroup_path}', which is not a "
                f"controllable systemd unit (scope/service)"
            )
            return None, None

        if '/system.slice/' in cgroup_path:
            unit_type = 'system_service'
        elif unit_name.endswith('.scope'):
            unit_type = 'scope'
        else:
            unit_type = 'service'

        logger.debug(f"Resolved process {app_id} -> unit {unit_name} ({unit_type})")
        return unit_name, unit_type

    def _is_system_service(self, unit_name: str) -> bool:
        """Return True if *unit_name* lives under /sys/fs/cgroup/system.slice.

        System services (e.g. ``hs_agent.service``) must be controlled via
        ``sudo systemctl set-property --runtime`` without ``--user``.  User
        services (under user.slice) use ``systemctl --user set-property``.
        """
        system_cg = os.path.join(self.cgroup_mount, 'system.slice', unit_name)
        return os.path.isdir(system_cg)

    def _set_resource_quota(
            self,
            app_id: str,
            cpu_quota: Optional[int] = None,
            mem_high: Optional[int] = None,
            io_weight: Optional[int] = None,
            is_restore: bool = False,
            prefer_cgroupfs: bool = False,
            _systemctl_timeout: Optional[float] = None,
            _sync_gen: Optional[int] = None,
    ) -> bool:
        """
        Set resource limits safely (CPU / memory / IO).
        :param prefer_cgroupfs: passive limits only.  Write cpu.max / memory.high
            directly and verify them, then let systemd catch up in the background
            once the memory.high reclaim is done.  Needed because a memory.high
            write reclaims in the writer, and when systemd is that writer its main
            loop stalls (every --user systemctl call then times out, for any unit)
            for as long as the hog takes to shrink.  If the direct write cannot be
            verified, falls back to systemctl (2 attempts of at most 5 s).  Manual
            limits and restores never take this path.
        :param _systemctl_timeout, _sync_gen: internal, used by the background sync.
        :param cpu_quota: CPU percentage (None = no change, valid range 1-100)
        :param mem_high: Memory soft limit in MB (None = no change, must be > 0)
        :param io_weight: IO weight (None = no change, valid range 1-10000, default 100)
        :param is_restore: When True, clear all limits and restore defaults
        """
        unit_type = "scope"
        if cpu_quota is not None and not (1 <= cpu_quota <= 100):
            logger.warning(f"Invalid cpu_quota {cpu_quota}, must be 1-100. no limit for cpu.")
            cpu_quota = None

        if mem_high is not None and mem_high <= 0:
            logger.warning(f"Invalid mem_high {mem_high}, no limit for mem.")
            mem_high = None

        if io_weight is not None and not (1 <= io_weight <= 10000):
            logger.warning(f"Invalid io_weight {io_weight}, no limit for io.")
            io_weight = None

        if not is_restore and cpu_quota is None and mem_high is None and io_weight is None:
            return True

        scopes = self.get_user_scopes()
        services = self.get_app_services()

        if app_id.endswith('.scope'):
            matching_app = app_id
            if matching_app in scopes:
                unit_type = 'scope'
            elif self._is_system_service(app_id):
                unit_type = 'system_service'
            else:
                unit_type = 'service'
        elif app_id.endswith('.service'):
            matching_app = app_id
            # System services (under /sys/fs/cgroup/system.slice/) must use
            # "sudo systemctl" without "--user"; user services use "--user".
            unit_type = 'system_service' if self._is_system_service(app_id) else 'service'
        elif app_id.endswith('.desktop'):
            app_base_name = app_id.replace('.desktop', '').split('.')[-1].lower()
            matching_app = next(
                (unit for unit in scopes + services if app_base_name in unit.lower()),
                None
            )
            unit_type = 'scope' if matching_app in scopes else 'service'
        else:
            # systemctl must target the process's containing scope or service.
            matching_app, resolved_type = self._resolve_process_unit(app_id)
            unit_type = resolved_type or 'scope'

        logger.debug(f"matching_app: {matching_app} for app_id: {app_id}")
        if not matching_app:
            logger.warning(f"No matching unit for {app_id}")
            return False

        if _sync_gen is None:
            # A foreground change supersedes any background sync still queued.
            self._invalidate_sync(matching_app)
        # Passive limits: the cgroup is written directly first (see the docstring).
        passive = bool(prefer_cgroupfs and not is_restore and _sync_gen is None)
        if passive and self._apply_via_cgroupfs(matching_app, cpu_quota, mem_high):
            self._schedule_systemd_sync(matching_app, app_id, cpu_quota, mem_high, io_weight)
            return True

        properties = []
        if not is_restore:
            if cpu_quota is not None:
                properties.append(f"CPUQuota={cpu_quota * self.cpus}%")
            else:
                properties.append("CPUQuota=")
            if mem_high is not None:
                properties.append(f"MemoryHigh={mem_high}M")
            else:
                properties.append("MemoryHigh=")
            # Do not modify IOWeight: it can detach the io controller and race
            # with IOController io.max writes, causing EACCES.
        else:
            # IOWeight remains unchanged; see the io.max constraint above.
            properties.extend([
                "CPUQuota=",
                "MemoryHigh=",
            ])

        _MAX_RETRIES = self._PASSIVE_RETRIES if passive else 3
        if passive:
            _systemctl_timeout = self._SYNC_TIMEOUT
        try:
            dbus_address = None
            if getattr(self.config, "vendor", "") == "generic" and unit_type not in ('scope', 'system_service'):
                # User-space .service unit: smartune is root, so drop to the
                # desktop user to reach their `systemd --user` session bus.
                session_user = self._resolve_session_user()
                if not session_user:
                    raise Exception("Cannot resolve desktop user for user-scope systemctl")
                # Derive the DBus address from the *resolved* user's uid, not the
                # current (root) uid, otherwise systemctl --user would target the
                # wrong session bus (/run/user/0/bus).
                try:
                    session_uid = pwd.getpwnam(session_user).pw_uid
                except KeyError:
                    raise Exception(f"Cannot resolve uid for desktop user {session_user}")
                dbus_address = app_utils.get_dbus_address(session_uid)
                if not dbus_address:
                    raise Exception("Failed to retrieve DBus session address")
                cmd_base = [
                    'sudo', '-u', session_user,
                    f'DBUS_SESSION_BUS_ADDRESS={dbus_address}',
                    'systemctl', '--user', 'set-property', '--runtime', matching_app
                ]
            else:
                # System scopes/services (and non-generic vendors): smartune
                # already runs as root, so no sudo prefix is needed.
                cmd_base = ['systemctl', 'set-property', '--runtime', matching_app]

            cmd = cmd_base + properties

            # Merge the DBus address into the existing environment rather than
            # replacing it, so PATH/locale (needed to resolve sudo/systemctl)
            # are preserved.
            run_env = os.environ.copy()
            if dbus_address:
                run_env["DBUS_SESSION_BUS_ADDRESS"] = dbus_address

            logger.info(f"Executing command: {' '.join(cmd)}")
            for attempt in range(1, _MAX_RETRIES + 1):
                if _sync_gen is not None and self._sync_is_stale(matching_app, _sync_gen):
                    logger.info(f"Background systemd sync for {matching_app} superseded; stopping")
                    return False
                try:
                    result = self._run_systemctl(cmd, env=run_env, timeout=_systemctl_timeout)
                    logger.info(f"Executed result: {result}")
                    # systemctl exiting 0 only means systemd accepted the
                    # property.  Confirm against cgroupfs, never against
                    # `systemctl show`: the property keeps reporting whatever
                    # systemd last set even after a direct write has replaced
                    # it in the kernel, so drift would be invisible exactly
                    # where it matters.
                    verdict = self.verify_applied_limits(
                        matching_app, cpu_quota, mem_high, is_restore)
                    if is_restore and verdict is not None and not verdict.get("ok"):
                        # systemd only writes what it believes changed.  After a direct
                        # cgroupfs limit whose systemd sync has not happened yet, it believes
                        # nothing is set, so "CPUQuota=" writes nothing and cpu.max stays
                        # capped while the registry says the app is restored.
                        self._clear_limits_via_cgroupfs(matching_app)
                    return True
                except subprocess.CalledProcessError as e:
                    stderr = (e.stderr or "").strip()
                    if "not found" in stderr or "not loaded" in stderr:
                        # The unit is gone (its cgroup directory can linger for a moment, which
                        # is why callers that checked for it first still get here).  Retrying
                        # cannot help, and a limit dies with its unit: for a restore that is
                        # the outcome wanted.
                        if is_restore:
                            logger.info(f"{matching_app} is already gone; nothing to restore")
                            return True
                        logger.warning(f"{matching_app} is gone ({stderr}); not retrying")
                        return False
                    logger.warning(
                        f"Attempt {attempt}/{_MAX_RETRIES} failed for {matching_app}: "
                        f"returncode={e.returncode}, stderr={stderr}"
                    )
                    if attempt < _MAX_RETRIES:
                        time.sleep(0.5)
                except subprocess.TimeoutExpired:
                    logger.warning(
                        f"Attempt {attempt}/{_MAX_RETRIES} timed out for {matching_app} "
                        f"after {_systemctl_timeout}s"
                    )

            if _sync_gen is not None:
                # Background sync only: the cap is already in force, so this is not an error.
                logger.warning(f"systemd sync for {matching_app} failed after {_MAX_RETRIES} attempts")
            else:
                logger.error(f"Failed to set resource for {matching_app} after {_MAX_RETRIES} attempts")
            return False
        except Exception as e:
            logger.error(f"Set resource failed: {str(e)}")
            return False

    @staticmethod
    def _run_systemctl(cmd, env, timeout):
        """Run a (sudo -u ... systemctl ...) command; on timeout kill the whole tree.

        Without a timeout this is the plain ``subprocess.run`` the manual path has
        always used.  With one, ``subprocess.run`` would kill only its direct child --
        ``sudo`` -- and leave the ``systemctl`` under it queued on a busy systemd.
        """
        if timeout is None:
            return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, check=True, env=env)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=env, start_new_session=True)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            Controller._kill_process_tree(proc)
            try:
                proc.communicate(timeout=5)
            except Exception:  # nosec - best effort reaping
                pass
            raise
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, cmd, out, err)
        return subprocess.CompletedProcess(cmd, 0, out, err)

    @staticmethod
    def _kill_process_tree(proc) -> None:
        """SIGKILL *proc*, everything under it, and its process group."""
        victims = []
        try:
            import psutil
            victims = psutil.Process(proc.pid).children(recursive=True)
        except Exception:  # nosec - psutil missing or the process is already gone
            pass
        for child in victims:
            try:
                child.kill()
            except Exception:  # nosec - already exited
                pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)    # new session: pgid == pid
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass

    # -- direct cgroupfs path (passive limits) -------------------------------------
    _SYNC_TIMEOUT = 5.0     # seconds per systemctl call (passive limits and the background sync)
    _PASSIVE_RETRIES = 2    # systemctl attempts for a passive limit when the direct write is unavailable
    _SYNC_ROUNDS = 3        # rounds of (up to 3 attempts); the cap is already in force
    _SYNC_ROUND_DELAY = 2.0

    def _enable_controller(self, cgroup_dir: str, controller: str) -> bool:
        """Delegate *controller* down to *cgroup_dir*'s parent (cgroup.subtree_control).

        Same idea as ``IOController.enable_io_controller``.  Needed because
        ``cpu.max`` only exists where the controller is enabled in the parent, and
        systemd drops ``+cpu`` again when no unit carries a CPUQuota.
        """
        mount = os.path.realpath(self.cgroup_mount)
        parent = os.path.dirname(os.path.realpath(cgroup_dir))
        chain = []
        current = parent
        while current.startswith(mount):
            chain.append(current)
            if current == mount:
                break
            current = os.path.dirname(current)
        for directory in reversed(chain):  # top-down: a child can only enable what its parent has
            control = os.path.join(directory, "cgroup.subtree_control")
            try:
                with open(control, encoding="utf-8") as handle:
                    if controller in handle.read().split():
                        continue
                app_utils.write_cgroup_file(f"+{controller}", control)
            except OSError as exc:
                logger.debug(f"Cannot enable {controller} in {directory}: {exc}")
                return False
        return True

    def _apply_via_cgroupfs(self, unit: str, cpu_quota: Optional[int],
                            mem_high: Optional[int]) -> bool:
        """Write cpu.max / memory.high straight into cgroupfs and read them back.

        Same values systemd would write for ``CPUQuota=<q*cpus>%`` / ``MemoryHigh=<m>M``
        (``<q*cpus*1000> 100000`` and ``<m*1048576>``).  Returns False -- leaving the
        caller to use systemctl -- if the cgroup is unknown, a controller cannot be
        enabled, a write fails, or the read-back does not match.
        """
        path = self.find_cgroup_dir(unit)
        if not path:
            return False
        cpu_value = "max 100000" if cpu_quota is None else f"{int(cpu_quota * self.cpus * 1000)} 100000"
        mem_value = "max" if mem_high is None else str(int(mem_high) * 1024 * 1024)
        try:
            for name, value, controller, clearing in (
                    ("cpu.max", cpu_value, "cpu", cpu_quota is None),
                    ("memory.high", mem_value, "memory", mem_high is None)):
                # A memory.high write reclaims in the writer until the cgroup is under
                # the new limit -- that reclaim is what actually brings a hog down and
                # ends the critical pressure, so it must happen (it is what systemd did
                # for us before).  But it takes ~10 s per 2 GB, so it runs off the
                # caller's thread; the limit itself is set before reclaim starts.
                target = os.path.join(path, name)
                if not os.path.exists(target):
                    if clearing:
                        continue  # no file == no cap in force
                    if not self._enable_controller(path, controller) or not os.path.exists(target):
                        logger.info(f"{name} unavailable for {unit}")
                        return False
                if name == "memory.high":
                    self._write_memory_high(unit, value, target)
                else:
                    app_utils.write_cgroup_file(value, target)
        except OSError as exc:
            logger.warning(f"Direct cgroupfs write failed for {unit}: {exc}")
            return False
        verdict = self.verify_applied_limits(unit, cpu_quota, mem_high, False)
        if not verdict or not verdict.get("ok"):
            logger.warning(f"Direct cgroupfs write for {unit} did not read back")
            return False
        logger.info(f"Limit applied to {unit} directly in cgroupfs: "
                    f"cpu.max='{cpu_value}' memory.high={mem_value}")
        return True

    def _clear_limits_via_cgroupfs(self, unit: str) -> bool:
        """Lift whatever cpu.max / memory.high caps are still in force on *unit*."""
        path = self.find_cgroup_dir(unit)
        if not path:
            return False
        try:
            for name, unlimited in (("cpu.max", "max 100000"), ("memory.high", "max")):
                target = os.path.join(path, name)
                try:
                    with open(target, encoding="utf-8") as handle:
                        current = handle.read().split()
                except OSError:
                    continue                      # controller not delegated: nothing is capped
                if current and current[0] != "max":
                    app_utils.write_cgroup_file(unlimited, target)
        except OSError as exc:
            logger.warning(f"Could not clear the remaining cgroup limits of {unit}: {exc}")
            return False
        logger.warning(f"systemctl restore of {unit} left cgroup limits in force; cleared them directly")
        return True

    _MEMORY_HIGH_WAIT = 1.0  # seconds to wait for the write before leaving the reclaim to run on

    def _write_memory_high(self, unit: str, value: str, target: str) -> None:
        """Write memory.high; let the kernel's reclaim-in-the-writer run in the background.

        The kernel stores the new limit first and only then reclaims, so once the
        write has had a moment the value reads back and the caller can go on.  A
        failure (EINVAL, EACCES, ...) comes back immediately and is re-raised here.
        """
        outcome = []
        finished = threading.Event()
        with self._sync_lock:
            self._prune_reclaims()
            self._reclaim_done.setdefault(unit, []).append(finished)

        def write():
            try:
                app_utils.write_cgroup_file(value, target)
            except OSError as exc:
                outcome.append(exc)
            finally:
                finished.set()

        threading.Thread(target=write, daemon=True, name=f"memory-high-{unit[:40]}").start()
        # Wait only as long as it takes the value to read back: the kernel stores the limit
        # before it starts reclaiming, so that is a few milliseconds, not the fixed second it
        # used to cost every limit.  _MEMORY_HIGH_WAIT is just the upper bound, for a writer
        # thread that is slow to get scheduled on a machine at 100% CPU.
        deadline = time.monotonic() + self._MEMORY_HIGH_WAIT
        while True:
            if finished.wait(0.02):
                if outcome:
                    raise outcome[0]
                return
            if self._memory_high_reads_back(target, value) or time.monotonic() >= deadline:
                logger.info(f"memory.high of {unit} set; reclaim down to the new limit continues in the background")
                return

    @staticmethod
    def _memory_high_reads_back(target: str, value: str) -> bool:
        try:
            with open(target, encoding="utf-8") as handle:
                raw = handle.read().strip()
        except OSError:
            return False
        if value == "max":
            return raw == "max"
        try:
            return abs(int(raw) - int(value)) <= 4096      # the kernel rounds down to a page
        except ValueError:
            return False

    def _prune_reclaims(self) -> None:
        """Drop finished reclaim Events.  Caller holds ``_sync_lock``."""
        for unit in list(self._reclaim_done):
            self._reclaim_done[unit] = [e for e in self._reclaim_done[unit] if not e.is_set()]
            if not self._reclaim_done[unit]:
                del self._reclaim_done[unit]

    def reclaim_in_progress(self) -> bool:
        """True while a direct memory.high write is still reclaiming a cgroup."""
        with self._sync_lock:
            self._prune_reclaims()
            return bool(self._reclaim_done)

    def _invalidate_sync(self, unit: str) -> None:
        with self._sync_lock:
            self._sync_gen[unit] = self._sync_gen.get(unit, 0) + 1

    def _sync_is_stale(self, unit: str, gen: int) -> bool:
        with self._sync_lock:
            return self._sync_gen.get(unit, 0) != gen

    def _schedule_systemd_sync(self, unit: str, app_id: str, cpu_quota: Optional[int],
                               mem_high: Optional[int], io_weight: Optional[int]) -> None:
        """Make systemd's record of *unit* match what was just written to cgroupfs.

        systemd re-applies the values it remembers on daemon-reload or any later
        property change of the unit, which would overwrite a direct write.  The
        cap is already in force, so this runs in the background with a short
        per-call timeout and never blocks the caller; only the newest target for
        a unit is synced.
        """
        with self._sync_lock:
            gen = self._sync_gen.get(unit, 0) + 1
            self._sync_gen[unit] = gen
        threading.Thread(
            target=self._run_systemd_sync,
            args=(unit, app_id, cpu_quota, mem_high, io_weight, gen),
            daemon=True, name=f"systemd-sync-{unit[:40]}",
        ).start()

    _SYNC_RECLAIM_WAIT = 600.0   # most we wait for a memory.high reclaim before syncing anyway

    def _run_systemd_sync(self, unit, app_id, cpu_quota, mem_high, io_weight, gen) -> None:
        # Telling systemd the value while the kernel is still reclaiming makes systemd
        # run the same reclaim in its own main loop and stall; wait until it is done.
        with self._sync_lock:
            reclaims = list(self._reclaim_done.get(unit, ()))
        deadline = time.monotonic() + self._SYNC_RECLAIM_WAIT
        for reclaim in reclaims:
            while not reclaim.wait(1.0):
                if self._sync_is_stale(unit, gen) or time.monotonic() > deadline:
                    break
        for round_no in range(1, self._SYNC_ROUNDS + 1):
            if self._sync_is_stale(unit, gen):
                return
            try:
                ok = self._set_resource_quota(
                    app_id, cpu_quota=cpu_quota, mem_high=mem_high, io_weight=io_weight,
                    _systemctl_timeout=self._SYNC_TIMEOUT, _sync_gen=gen)
            except Exception as exc:
                logger.warning(f"systemd sync for {unit} raised: {exc}")
                ok = False
            if ok:
                logger.info(f"systemd record for {unit} now matches cgroupfs")
                return
            time.sleep(self._SYNC_ROUND_DELAY)
        logger.warning(
            f"systemd record for {unit} could not be synced after {self._SYNC_ROUNDS} rounds; "
            f"the cap is in force but a daemon-reload may revert it")

    def set_cpu_quota(self, app_id: str, cpu_quota: int, is_restore: bool = False):
        if is_restore:
            logger.debug(f"Restoring CPU quota for {app_id}")
            cpu_quota = None
        else:
            logger.debug(f"Setting CPU quota for {app_id} to {cpu_quota}%")

        return self._set_resource_quota(
            app_id,
            cpu_quota=cpu_quota,
            is_restore=is_restore
        )

    def set_mem_high(self, app_id: str, mem_high: Optional[str] = None, is_restore: bool = False):
        if is_restore:
            logger.debug(f"Restoring memory limit for {app_id}")
            mem_high = None
        else:
            logger.debug(f"Setting memory limit for {app_id} to {mem_high}")

        return self._set_resource_quota(
            app_id,
            mem_high=mem_high,
            is_restore=is_restore
        )

    def set_io_weight(self, app_id: str, io_weight: Optional[int] = None, is_restore: bool = False):
        if is_restore:
            logger.debug(f"Restoring IO weight for {app_id}")
            io_weight = None
        elif io_weight is not None and not (1 <= io_weight <= 10000):
            raise ValueError("IOWeight must be 1-10000")
        else:
            logger.debug(f"Setting IO weight for {app_id} to {io_weight}")

        return self._set_resource_quota(
            app_id,
            io_weight=io_weight,
            is_restore=is_restore
        )

    def set_all_resources(self, app_id: str, cpu_quota: Optional[int] = None, mem_high: Optional[int] = None,
                          io_weight: Optional[int] = None, is_restore: bool = False,
                          prefer_cgroupfs: bool = False):
        """Set resource limits for an application (CPU, memory, and IO)."""
        if not is_restore and self_guard.is_protected(app_id):
            logger.error("Refusing to limit %s: %s", app_id, self_guard.refusal([app_id]))
            return False
        if is_restore:
            logger.debug(f"Restoring ALL resources for {app_id}")
            cpu_quota = mem_high = io_weight = None
        else:
            logger.debug(
                f"Setting resources for {app_id}: "
                f"CPU={cpu_quota}%, MEM={mem_high}M, IO={io_weight}"
            )

        return self._set_resource_quota(
            app_id,
            cpu_quota=cpu_quota,
            mem_high=mem_high,
            io_weight=io_weight,
            is_restore=is_restore,
            prefer_cgroupfs=prefer_cgroupfs
        )


    def set_weight(self, cgroup: str, weight: int) -> bool:
        """Set CPU weight for a cgroup"""
        path = os.path.join(self.cgroup_mount, cgroup, "cpu.weight")
        try:
            with open(path, 'w') as f:
                f.write(str(weight))
            return True
        except (FileNotFoundError, PermissionError):
            return False
