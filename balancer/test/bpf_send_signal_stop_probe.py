# Copyright (c) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Probe: the in-kernel launch hold in controller/bpf_event.c, on a real kernel.

Loads the production BPF program (not a copy), so one run covers: it compiles and
passes the verifier, and a watched exec is stopped by the kernel itself.  Needs root:

    sudo python3 balancer/test/bpf_send_signal_stop_probe.py

Checks, in order:
  1. gate off            a watched comm is not touched
  2. gate on             the task is in state 'T' before the new image ran anything
                         (its marker file is absent), has forked nothing, the exec event
                         says held=1, and the stop sits in `unacked`
  3. release             user space's SIGCONT lets it run to completion
  4. case                an upper-case comm still matches the lower-cased map key
  5. not watched         another comm is untouched while the gate is on
  6. same-name child     a child that re-execs under the same comm as its parent (an
                         Electron/Chrome helper) is not held; only the main process is
  7. exit cleanup        a held task that is killed leaves nothing in `unacked`
"""

import ctypes as ct
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from bcc import BPF

BPF_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "controller", "bpf_event.c")
WATCHED = b"stoptarget"
APP_EXEC = 1


def state(pid: int) -> str:
    with open(f"/proc/{pid}/stat") as f:
        return f.read().rsplit(")", 1)[1].split()[0]


def child_count(pid: int) -> int:
    n = 0
    for tid in os.listdir(f"/proc/{pid}/task"):
        with open(f"/proc/{pid}/task/{tid}/children") as f:
            n += len(f.read().split())
    return n


class Probe:
    def __init__(self):
        self.b = BPF(src_file=os.path.realpath(BPF_FILE), cflags=["-Wno-duplicate-decl-specifier"])
        self.held_events = {}   # pid -> held flag of its APP_EXEC event
        self.b["events"].open_perf_buffer(self._on_event, lost_cb=lambda cpu, n: print(f"  lost {n} events"))
        key = self.b["hold_comm"].Key()
        key.comm = WATCHED
        self.b["hold_comm"][key] = ct.c_ubyte(1)
        self.failures = []

    def _on_event(self, cpu, data, size):
        ev = self.b["events"].event(data)
        if ev.type == APP_EXEC:
            self.held_events[ev.pid] = ev.held

    def gate(self, on: bool):
        self.b["hold_gate"][ct.c_int(0)] = ct.c_uint(1 if on else 0)

    def pump(self, seconds: float):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.b.perf_buffer_poll(timeout=50)

    def unacked(self):
        return {k.value for k, _ in self.b["unacked"].items()}

    def check(self, label, got, want):
        ok = got == want
        print(f"  {'ok  ' if ok else 'FAIL'} {label}: {got!r}" + ("" if ok else f"  (want {want!r})"))
        if not ok:
            self.failures.append(label)


def main() -> int:
    if os.geteuid() != 0:
        print("run as root")
        return 2

    pr = Probe()
    work = tempfile.mkdtemp(prefix="bpfhold_")
    procs = []
    try:
        shell = os.path.realpath("/bin/sh")
        paths = {n: os.path.join(work, n) for n in ("stoptarget", "StopTarget", "othertarget")}
        for p in paths.values():
            shutil.copy2(shell, p)

        def run(name, script):
            p = subprocess.Popen([paths[name], "-c", script])
            procs.append(p)
            return p

        def marker(n):
            return os.path.join(work, f"m{n}")

        print("1. gate off")
        pr.gate(False)
        p = run("stoptarget", f"touch {marker(1)}; sleep 30")
        pr.pump(0.5)
        pr.check("state", state(p.pid), "S")
        pr.check("marker created", os.path.exists(marker(1)), True)
        pr.check("event held flag", pr.held_events.get(p.pid), 0)

        print("2. gate on")
        pr.gate(True)
        p = run("stoptarget", f"touch {marker(2)}; sleep 30")
        pr.pump(0.5)
        pr.check("state", state(p.pid), "T")
        pr.check("marker created", os.path.exists(marker(2)), False)
        pr.check("children forked", child_count(p.pid), 0)
        pr.check("event held flag", pr.held_events.get(p.pid), 1)
        pr.check("recorded in unacked", p.pid in pr.unacked(), True)

        print("3. release")
        os.kill(p.pid, signal.SIGCONT)
        del pr.b["unacked"][ct.c_uint(p.pid)]
        pr.pump(0.5)
        pr.check("marker created", os.path.exists(marker(2)), True)
        pr.check("state", state(p.pid) != "T", True)
        pr.check("unacked cleared", p.pid in pr.unacked(), False)

        print("4. upper-case comm")
        p = run("StopTarget", f"touch {marker(4)}; sleep 30")
        pr.pump(0.5)
        pr.check("state", state(p.pid), "T")
        pr.check("marker created", os.path.exists(marker(4)), False)
        os.kill(p.pid, signal.SIGCONT)
        del pr.b["unacked"][ct.c_uint(p.pid)]

        print("5. not watched")
        p = run("othertarget", f"touch {marker(5)}; sleep 30")
        pr.pump(0.5)
        pr.check("state", state(p.pid) != "T", True)
        pr.check("marker created", os.path.exists(marker(5)), True)

        print("6. same-name child of a watched process")
        pr.gate(False)   # let the parent through, then arm the gate for its child only
        parent = run("stoptarget", f"sleep 1; {paths['stoptarget']} -c 'touch {marker(6)}; sleep 30'; true")
        pr.pump(0.4)
        pr.gate(True)
        pr.pump(1.2)
        pr.check("child ran (not held)", os.path.exists(marker(6)), True)
        pr.check("held pids", sorted(pr.unacked() - {p.pid}), [])

        print("7. held task killed")
        q = run("stoptarget", "sleep 30")
        pr.pump(0.4)
        pr.check("held", q.pid in pr.unacked(), True)
        q.kill()
        q.wait()
        pr.pump(0.3)
        pr.check("unacked after exit", q.pid in pr.unacked(), False)
    finally:
        pr.gate(False)
        for p in procs:
            try:
                p.kill()
                p.wait()
            except Exception:
                pass
        shutil.rmtree(work, ignore_errors=True)

    print("PASS" if not pr.failures else f"FAIL: {pr.failures}")
    return 0 if not pr.failures else 1


if __name__ == "__main__":
    sys.exit(main())
