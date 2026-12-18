#!/usr/bin/env python3
# Copyright (c) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""Manual end-to-end check of the passive-limit path, driven by ``stress``.

NOT a unit test (it needs a running SmarTune, the ``stress`` tool and real memory pressure);
the unit tests are test_cgroupfs_first_limit.py, test_held_apps.py, test_consumer_thresholds.py.

It starts memory hogs, each in its own transient user scope (``smt-stress-N.scope``), then
watches cgroupfs -- the only honest source for what is actually limited -- and reports:

  single     one large hog.  Expect: only that scope gets cpu.max / memory.high, within seconds
             of the system going critical, and nothing else on the machine is limited.
  two        two large hogs.  Expect: the first is limited; the second only if the system is
             still critical afterwards.  Still nothing outside the stress scopes.
  aggregate  several hogs that are each *below* the per-app bar (14% of MemTotal) but add up to
             more than half of it.  Expect: they are limited one at a time, with the wait
             between limits growing (5 s, 15 s, 45 s, 120 s).

"Limited" means cpu.max or memory.high is no longer "max" in the scope's cgroup.  "Unexpected"
means any other cgroup under user.slice / system.slice whose limits changed during the run.

With --log (default: logs/multi_tasks_latest.log, readable only as root) it also prints the
SmarTune log lines that explain what happened and the gaps between consecutive limits.

Safety: the machine IS pushed towards OOM.  A watchdog kills every hog when MemAvailable +
SwapFree drops under --floor-gb or --timeout passes, and the scopes are always stopped on exit.
Close what you care about first.

Usage:
    python3 balancer/test/stress_limit_scenario.py single    --yes
    sudo python3 balancer/test/stress_limit_scenario.py aggregate --yes   # sudo: read the log too
    python3 balancer/test/stress_limit_scenario.py two --dry-run          # show the plan only
"""

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import time

CG = "/sys/fs/cgroup"
UNIT_PREFIX = "smt-stress-"
PER_APP_BAR = 0.15            # consumer_thresholds.MEM_FRACTION
AGG_BAR = 0.50                # consumer_thresholds.AGG_MEM_FRACTION
UNLIMITED = ("max", "max 100000", "")


def meminfo_gb():
    values = {}
    with open("/proc/meminfo") as handle:
        for line in handle:
            key, _, rest = line.partition(":")
            values[key] = int(rest.split()[0]) / 1024 / 1024
    return values


def desktop_uid():
    """The user whose session owns the apps: the sudo caller when run as root."""
    return os.getuid() if os.getuid() != 0 else int(os.environ.get("SUDO_UID", 1000))


def uid_slice_dir():
    uid = desktop_uid()
    return uid, f"{CG}/user.slice/user-{uid}.slice/user@{uid}.service/app.slice"


def as_desktop_user(cmd):
    """Prefix *cmd* so ``systemd-run --user`` / ``systemctl --user`` reach the desktop user's
    manager.  Under sudo they would otherwise talk to root's (nonexistent) one and the scopes
    would never be created."""
    if os.getuid() != 0:
        return cmd
    uid = desktop_uid()
    return ["sudo", "-u", f"#{uid}", f"XDG_RUNTIME_DIR=/run/user/{uid}",
            f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus"] + cmd


def read(path):
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return None


def limits_of(path):
    """(cpu.max, memory.high, io.max) as read.  io.max is the disk-IO channel's cap: a hog that
    swaps heavily gets capped there too, and ignoring it reports such a hog as "not limited"."""
    return (read(os.path.join(path, "cpu.max")), read(os.path.join(path, "memory.high")),
            read(os.path.join(path, "io.max")))


def is_limited(limits):
    cpu, mem, io = limits
    return (cpu not in UNLIMITED and cpu is not None and not cpu.startswith("max")) or \
           (mem not in UNLIMITED and mem is not None) or bool(io)


def capped(limits):
    """Names of the channels that are capped in *limits*."""
    cpu, mem, io = limits
    names = set()
    if cpu and not cpu.startswith("max"):
        names.add("cpu.max")
    if mem and mem != "max":
        names.add("memory.high")
    if io:
        names.add("io.max")
    return names


def describe(limits):
    """Only the channels that are actually capped, e.g. 'cpu.max=180000 100000 memory.high=1605369856'."""
    cpu, mem, io = limits
    parts = []
    if cpu and not cpu.startswith("max"):
        parts.append(f"cpu.max={cpu}")
    if mem and mem != "max":
        parts.append(f"memory.high={mem}")
    if io:
        parts.append("io.max=" + io.replace("\n", "; "))
    return " ".join(parts) or "unlimited"


def snapshot_all():
    """cgroup path -> (cpu.max, memory.high, io.max) for everything under user.slice and system.slice."""
    snap = {}
    for top in ("user.slice", "system.slice"):
        for root, dirs, _files in os.walk(os.path.join(CG, top)):
            snap[root] = limits_of(root)
    return snap


def plan(scenario, mem_gb_override, headroom_gb=-2.0):
    info = meminfo_gb()
    total, avail = info["MemTotal"], info["MemAvailable"]
    # Critical needs the raw pressure score to reach 1.0, which in practice means MemAvailable at or
    # under ~6% of MemTotal (free 7% still reads 0.99 = "high").  Merely filling the box does not
    # get there: the kernel swaps the hogs out and MemAvailable hovers around 7-9%.  So the hogs are
    # sized to *exceed* what is free by -headroom (default 2 GB, paid for out of swap), which keeps
    # reclaim going and pins MemAvailable low.  A positive --headroom-gb leaves that much free instead.
    # Never ask for more than RAM + swap can hold with ~2.5 GB to spare, or the watchdog would
    # have to kill the run before it proves anything.
    cap = avail + max(0.0, info["SwapFree"] - 2.5)
    headroom = max(1.0, min(avail - headroom_gb, cap))
    if scenario == "single":
        size = mem_gb_override or round(headroom, 1)
        return [size], total, avail
    if scenario == "two":
        size = mem_gb_override or round(headroom / 2, 1)
        return [size, size], total, avail
    size = mem_gb_override or round(total * (PER_APP_BAR - 0.01), 1)    # just under the per-app bar
    count = max(2, int(total * (AGG_BAR + 0.06) / size) + 1,            # just over the aggregate bar ...
                int(headroom / size) + 1)                               # ... and heavy enough to go critical
    count = max(2, min(count, int(cap / size)))
    return [size] * count, total, avail


def service_log():
    """The log file of the *running* SmarTune: multi_tasks_<its start time>.log.

    Not the multi_tasks_latest.log symlink: every Python process that imports the logger (unit
    tests, probes) creates a log of its own and repoints that link, so it may name a file the
    service never wrote to.
    """
    link = os.path.join(os.path.dirname(__file__), "..", "..", "logs", "multi_tasks_latest.log")
    try:
        pids = subprocess.run(["pgrep", "-f", "smartune.py"], capture_output=True, text=True).stdout.split()
        for pid in pids:
            cmd = open(f"/proc/{pid}/cmdline").read()
            if cmd.startswith("sudo"):
                continue
            started = subprocess.run(["ps", "-o", "lstart=", "-p", pid], capture_output=True,
                                     text=True).stdout.strip()
            stamp = time.strftime("%Y%m%d_%H%M%S", time.strptime(started, "%a %b %d %H:%M:%S %Y"))
            candidate = os.path.join(os.path.dirname(link), f"multi_tasks_{stamp}.log")
            if os.path.exists(candidate):
                return candidate
    except Exception:  # nosec - fall back to the link
        pass
    return link


def log_lines(path, since):
    """Interesting SmarTune log lines written after *since* (epoch seconds)."""
    if not path:
        return None
    try:
        with open(path) as handle:
            text = handle.read()
    except OSError:
        return None
    patterns = ("entered critical", "left critical", "Limit applied", "not limiting another app",
                "[auto-limit] skip", "no remaining candidate", "now matches cgroupfs",
                "could not be synced", "Failed to set resource", "timed out for", "Successfully limited",
                "reclaim down to the new limit")
    out = []
    for line in text.splitlines():
        match = re.search(r'"ts": "(\d{4}-\d\d-\d\dT[\d:.]+)\+\d\d:\d\d"', line)
        if not match:
            continue
        stamp = time.mktime(time.strptime(match.group(1)[:19], "%Y-%m-%dT%H:%M:%S"))
        if stamp < since or not any(p in line for p in patterns):
            continue
        msg = re.search(r'"msg": "(.*?)"\}?$', line)
        out.append((stamp, match.group(1)[11:23], msg.group(1) if msg else line[-160:]))
    return out


def stop_all():
    subprocess.run(as_desktop_user(["systemctl", "--user", "stop", f"{UNIT_PREFIX}*.scope"]),
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    subprocess.run(["pkill", "-x", "stress"], check=False)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("scenario", choices=("single", "two", "aggregate"))
    ap.add_argument("--mem-gb", type=float, help="size of each hog (default depends on the scenario)")
    ap.add_argument("--timeout", type=int, default=240, help="stop everything after this many seconds")
    ap.add_argument("--settle", type=int, default=45, help="keep watching this long after the last change")
    ap.add_argument("--floor-gb", type=float, default=1.0, help="watchdog: abort under MemAvailable+SwapFree")
    ap.add_argument("--headroom-gb", type=float, default=-2.0,
                    help="memory left free by the hogs; negative = overcommit by that much into swap "
                         "(default -2: needed to push the score from 0.99 to critical; lower = heavier)")
    ap.add_argument("--workers", type=int, default=2,
                    help="stress --vm workers per hog; each re-dirties its share, so more workers = "
                         "more page churn and a higher pressure score for the same memory")
    ap.add_argument("--log", default=None,
                    help="SmarTune log to read (default: the running service's own log; needs root)")
    ap.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and exit")
    args = ap.parse_args()

    if not shutil.which("stress"):
        sys.exit("`stress` is not installed (apt install stress)")
    sizes, total, avail = plan(args.scenario, args.mem_gb, args.headroom_gb)
    uid, app_slice = uid_slice_dir()
    print(f"scenario={args.scenario}  MemTotal={total:.1f} GB  MemAvailable={avail:.1f} GB")
    print(f"hogs: {len(sizes)} x {sizes[0]} GB ({args.workers} workers each) = {sum(sizes):.1f} GB "
          f"({sum(sizes) / total * 100:.0f}% of MemTotal; per app {sizes[0] / total * 100:.0f}%, "
          f"per-app bar {PER_APP_BAR * 100:.0f}%, aggregate bar {AGG_BAR * 100:.0f}%)")
    if args.scenario == "aggregate" and sizes[0] >= total * PER_APP_BAR * 0.95:
        print(f"warning: {sizes[0]} GB per hog is at the per-app bar ({total * PER_APP_BAR:.2f} GB), so "
              f"some hogs may count as large rather than as part of a group of small ones; "
              f"use --mem-gb {total * PER_APP_BAR * 0.93:.1f} or less")
    if sum(sizes) > avail:
        print(f"note: the hogs exceed MemAvailable by {sum(sizes) - avail:.1f} GB -- that part goes to swap "
              f"(SwapFree={meminfo_gb()['SwapFree']:.1f} GB); expect the machine to be sluggish while it runs")
    if args.dry_run:
        return 0
    if not args.yes and input("This pushes the machine towards OOM. Continue? [y/N] ").lower() != "y":
        return 1

    before = snapshot_all()
    started = time.time()
    # A fresh name per run: SmarTune's cached top-consumer list may still hold a previous run's
    # smt-stress-N (it is used even when stale), and a reused name would make that dead snapshot
    # look like the live app.
    run_id = time.strftime("%H%M%S")
    units = [f"{UNIT_PREFIX}{run_id}-{i + 1}" for i in range(len(sizes))]
    stop_all()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    first_limited = {}
    first_state = {}
    aborted = None
    try:
        for unit, size in zip(units, sizes):
            subprocess.Popen(
                as_desktop_user(
                    ["systemd-run", "--user", "--scope", f"--unit={unit}", "--quiet",
                     "stress", "--vm", str(args.workers),
                     "--vm-bytes", f"{int(size * 1024 / args.workers)}M", "--vm-keep",
                     "--timeout", str(args.timeout)]),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1.0)
        missing = [u for u in units if not os.path.isdir(f"{app_slice}/{u}.scope")]
        if missing:
            aborted = f"the hogs did not start (no scope for {', '.join(missing)}); nothing was tested"
        last_change = time.time()
        while not aborted and time.time() - started < args.timeout:
            info = meminfo_gb()
            if info["MemAvailable"] + info["SwapFree"] < args.floor_gb:
                aborted = f"watchdog: MemAvailable+SwapFree below {args.floor_gb} GB"
                break
            for unit in units:
                path = f"{app_slice}/{unit}.scope"
                if unit not in first_limited and os.path.isdir(path) and is_limited(limits_of(path)):
                    first_limited[unit] = time.time() - started
                    first_state[unit] = limits_of(path)
                    last_change = time.time()
                    print(f"  +{first_limited[unit]:5.1f}s  {unit} LIMITED  {describe(limits_of(path))}"
                          f"  MemAvailable={info['MemAvailable']:.1f} GB")
            if time.time() - last_change > args.settle and first_limited:
                break
            if time.time() - started > args.settle * 2 and not first_limited and time.time() - last_change > args.settle:
                break
            time.sleep(0.5)
    finally:
        after_units = {u: limits_of(f"{app_slice}/{u}.scope") for u in units}
        after = snapshot_all()
        stop_all()

    ours = {f"{app_slice}/{u}.scope" for u in units}
    unexpected = sorted(p for p, lim in after.items()
                        if p not in ours and p in before and lim != before[p] and is_limited(lim))
    print("\n=== result ===")
    if aborted:
        print("ABORTED:", aborted)
    for unit in units:
        state = "limited" if unit in first_limited else "not limited"
        when = f" after {first_limited[unit]:.1f}s" if unit in first_limited else ""
        print(f"  {unit}: {state}{when}   now: {describe(after_units[unit]) if unit in after_units else 'n/a'}")
    print("  unexpected (limited, but not ours):", unexpected or "none")

    log_path = os.path.normpath(args.log or service_log())
    lines = log_lines(log_path, started)
    if lines is None:
        print("\n(log not readable here -- run with sudo to see why SmarTune did what it did)")
    else:
        print(f"\n=== SmarTune log (since start): {log_path} ===")
        for _stamp, clock, msg in lines:
            print(f"  {clock}  {msg[:200]}")
        applied = [s for s, _c, m in lines if m.startswith("Limit applied")]
        gaps = [round(b - a) for a, b in zip(applied, applied[1:])]
        print(f"\n  critical reached: {any('entered critical' in m for _s, _c, m in lines)}"
              f"   limits applied: {len(applied)}   gaps between them (s): {gaps}")

    # A limit that was applied must still be in force when the run ends: the hogs are alive the
    # whole time, so anything lifted early is a premature restore (or a leaked half-restore).
    lifted = {}
    for unit in first_limited:
        lost = capped(first_state[unit]) - capped(after_units.get(unit, first_state[unit]))
        if lost:
            lifted[unit] = sorted(lost)
            print(f"  !! {unit}: {', '.join(sorted(lost))} was limited and later lifted while its hog was "
                  f"still running")
    verdict = []
    if lifted:
        verdict.append("FAIL: a limit was lifted while its hog was still running")
    if aborted and aborted.startswith("the hogs did not start"):
        verdict.append("FAIL: " + aborted)
    if unexpected:
        verdict.append("FAIL: something outside the stress scopes was limited")
    if not first_limited:
        verdict.append("INCONCLUSIVE: nothing limited (did the system reach critical?)")
    elif args.scenario == "aggregate" and len(first_limited) == 1:
        # One limit relieving the pressure is the *good* outcome: the others must then be left alone.
        print("\nnote: one small hog was limited and that was enough to leave critical; the rest "
              "were correctly left alone.")
    print("\nVERDICT:", "; ".join(verdict) if verdict else "OK")
    return 1 if any(v.startswith("FAIL") for v in verdict) else 0


if __name__ == "__main__":
    sys.exit(main())
