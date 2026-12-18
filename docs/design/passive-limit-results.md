<!-- Copyright (c) 2026 Intel Corporation -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# CPU / memory under pressure — measured effect of the passive limit

What the system channel actually does when memory runs out, measured end to end: memory
hogs drive the machine to `critical`, and SmarTune caps the right app **within about a
second**, while leaving the session, the shell and the editor alone.

[`pressure-algorithm.md`](pressure-algorithm.md) explains how the score and the level are
computed, and [`balancer.md`](balancer.md) lists every scenario the balancer acts on. This
document starts where those stop — at `system level = critical` with auto limiting on — and
shows what the limit path does to real machines. It is the system-channel counterpart of
[`disk-io-throttle-results.md`](disk-io-throttle-results.md).

Runs used throughout (all on the same machine, driven by
[`balancer/test/stress_limit_scenario.py`](../../balancer/test/stress_limit_scenario.py),
which starts `stress` hogs in transient `smt-stress-*.scope` units and reads what is really
in force from cgroupfs):

| | when | scenario | what it shows |
|---|---|---|---|
| **A1–A3** | 2026-12-17 17:26 / 17:27 / 17:33 | `two`, 2 hogs × ~13.8 GB, 10 workers each | the headline: critical → limit in 0.7–1.3 s |
| **B** | 2026-12-18 11:12 | `aggregate`, 6 hogs × 4.3 GB (14% each) | many small apps that only matter together |

The log lines quoted below are taken from the SmarTune service log of those runs.

---

## 1. The setup

- Machine: Intel Core 5 320 (6 CPUs), 31 GB RAM, swap that SmarTune grows on demand
  (5–19 GB free during these runs).
- `stress --vm N --vm-bytes … --vm-keep` per hog, each in its own scope, so SmarTune finds
  and limits it through the real product path.
- "Limited" means `cpu.max`, `memory.high` or `io.max` of the scope is no longer unlimited,
  read from cgroupfs. A run also fails if anything *outside* the stress scopes gets limited
  (`unexpected`), or if a limit is lifted while its hog is still running.
- The hogs are unmanaged apps, so they get the `undefined` row of `limit_policy` in
  [`config/config.yaml`](../../config/config.yaml): `cpu.rate.undefined 0.3` and
  `memory.rate.undefined 0.1` — a limited app keeps 30% of its CPU share and gets a
  `memory.high` of 10% of its working set.

---

## 2. The chain being exercised

```
pressure score ─► critical ─► candidate list ─► candidate checks ─► pacing ─► cpu.max + memory.high ─► systemd sync
 (algorithm doc)             (prefetched top N)  (large? alive?)    (5/15/45/120 s)  (direct, verified)      (after reclaim)
```

1. **The list is warmed before it is needed.** Every ~1 s pass checks the memory slope and
   the pre-OOM band; either starts a background top-consumer sample
   (`Memory climbing fast …`, `Memory entered the pre-OOM band`). By the time the level
   reaches `critical` the sample is already in the cache. A cached list older than 120 s is
   not acted on (`Critical resolve: cached top is Ns old … resampling`).
2. **A candidate must be worth limiting.** One app is *large* if it holds CPU ≥ 25% **or**
   memory ≥ 15% of MemTotal. Smaller candidates are skipped unless the small ones, leaving
   the large ones out, add up to CPU ≥ 70% or memory ≥ 50% — the "many small apps" case.
   Thresholds live in [`monitor/consumer_thresholds.py`](../../monitor/consumer_thresholds.py)
   and are shared by the batch test and the per-candidate test.
3. **The candidate is checked as it is now**, not as it was sampled: it must still have a
   live process in its cgroup (its pid snapshot is replaced by the live pids), and, when the
   floor applies, still be large (working set = `memory.current` + swap; a short live CPU
   reading only if memory alone does not qualify). A dead or shrunken entry is stepped over
   in the same pass.
4. **At most one limit per pass, then wait for it to bite.** Next limit no sooner than 5 s,
   then ×3 per further limit in the same critical episode (5, 15, 45, then 120 s). While a
   `memory.high` reclaim is still running the wait extends up to 90 s, and nothing new is
   taken once the live level has left `critical`. L2 memory reclaim keeps running meanwhile.
5. **The limit is written straight into cgroupfs** — `cpu.max` as `<cpu% × cpus × 1000> 100000`,
   `memory.high` as bytes — and read back. The kernel stores `memory.high` first and then
   reclaims *in the writer*, so that write runs on its own thread; the caller continues as
   soon as the value reads back. If the direct write is unavailable it falls back to
   `systemctl set-property` (2 tries, 5 s each).
6. **systemd is told afterwards**, once the reclaim has finished, so that a later
   `daemon-reload` replays the same value instead of the old one.

Manual limits and every restore keep the original `systemctl` path (a restore that systemd
did not fully apply is finished directly in cgroupfs).

---

## 3. Why the limit is written directly

Two measurements on a throw-away scope with a 3 GB hog explain the design.

| | measured |
|---|---|
| `systemctl --user set-property MemoryHigh=100M` on the hog | **15.0 s** |
| `systemctl --user set-property TasksMax=…` on an *unrelated* unit, issued 1 s later | **14.0 s** (idle baseline 0.00 s) |
| same hog, direct write of `memory.high`, caller returns | **0.047 s**; the reclaim finishes in the background after 13.5 s |
| same hog, unrelated unit during our reclaim | **0.03 s** |
| blocking `memory.high` write on a 2 GB hog | 10.8 s (≈ 5 s/GB) |

When systemd writes `memory.high` it reclaims in its own main loop, and every other
`--user` request waits behind it. Under a real hog (tens of GB) that is minutes — which is
why the limit is written to cgroupfs directly and systemd is told afterwards.

---

## 4. Runs A1–A3 — after

Same machine, same command, three runs (`two --headroom-gb 0.6 --workers 10`: 2 hogs of
~13.8 GB, so 20 allocators and a climb from idle to critical in about five seconds):

| | A1 | A2 | A3 |
|---|---|---|---|
| first `Memory climbing fast` | 17:26:14.18 (+25 pts) | 17:27:35.39 (+23) | 17:32:56.68 (+33) |
| top-consumer sample ready | 17:26:17.4 | 17:27:38.6 | 17:32:59.9 |
| **entered critical** | 17:26:18.52 | 17:27:39.40 | 17:33:01.10 |
| memory at that sample | 95% (free 5%) | 97% (free 3%) | 96% (free 4%) |
| **`Limit applied`** | 17:26:19.84 | 17:27:40.09 | 17:33:01.81 |
| **critical → limit** | **1.3 s** | **0.7 s** | **0.7 s** |
| `cpu.max` | `180000 100000` | `180000 100000` | `180000 100000` |
| `memory.high` | 1.37 GiB | 1.38 GiB | 1.38 GiB |
| left critical | 17:26:23.14 | 17:27:44.02 | 17:33:05.75 |
| systemd record synced | 17:26:38.6 | 17:27:59.8 | 17:33:21.4 |
| second hog limited? | no | no | no |
| unexpected limits | none | none | none |

A3's log, trimmed:

```
17:32:56.677  Memory climbing fast (+33 points across the window): warming top-consumer cache
17:32:58.684  Memory entered the pre-OOM band: warming top-consumer cache
17:32:59.891  Top-consumer fetch cost (memory_climbing): wall=3.21s cpu=0.156s (4.8% busy …)
17:33:01.102  System pressure entered critical – low-priority app launches will be intercepted
17:33:01.644  Adjusting resources for app_id=smt-stress-173256-1.scope … {'cpu_quota': 30, 'mem_high': 1410}
17:33:01.805  memory.high of smt-stress-173256-1.scope set; reclaim down to the new limit continues in the background
17:33:01.808  Limit applied to smt-stress-173256-1.scope directly in cgroupfs: cpu.max='180000 100000' memory.high=1478492160
17:33:02.823  [auto-limit] not limiting another app yet: previous limit applied 1s ago; waiting 5s before the next one …
17:33:05.748  System pressure left critical – low-priority app launch interception disabled
17:33:12.880  [auto-limit] not limiting another app yet: system pressure is no longer critical
17:33:21.410  systemd record for smt-stress-173256-1.scope now matches cgroupfs
```

Memory after the limit in A3 (the `[sys-level]` samples, 2.3 s apart): 96% → 94% → 91% →
86% → 81% → 76%. One limit on one hog was enough to take the machine out of `critical` in
4.6 s and down to `medium` in 11 s.

## 5. Run B — many small apps

Six hogs of 4.3 GB each: every one is *below* the per-app bar (14% < 15% of MemTotal), but
together they hold 83% of memory, so the batch qualifies through the aggregate rule.

```
11:11:59.367  Memory climbing fast (+14 points across the window): warming top-consumer cache
11:12:02.154  Top-consumer fetch cost (memory_climbing): wall=2.79s …           ← list sampled while the hogs still grow
11:12:06.303  System pressure entered critical            (memory 94%, free 6%)
11:12:06.384  [auto-limit] skip 'stress': cpu 24.3% / mem 4.30 GB is not a large consumer … and the small ones do not add up …
11:12:06.384  [auto-limit] skip 'MainThread': cpu 0.0% / mem 1.39 GB is not a large consumer …
              … 'gnome-remote-desktop-daemon', 'esbuild', 'gjs' skipped the same way
11:12:06.385  [auto-limit] no remaining candidate is above the per-app floor; taking a fresh sample and looking again in 3s
11:12:09.351  Top-consumer fetch cost (no_candidate): wall=2.97s …              ← the fresh sample, with all six hogs
11:12:09.934  Adjusting resources for app_id=smt-stress-111158-3.scope … {'cpu_quota': 30, 'mem_high': 441}
11:12:10.028  Limit applied … cpu.max='180000 100000' memory.high=462422016
11:12:13.257  System pressure left critical
11:12:18.164  systemd record for smt-stress-111158-3.scope now matches cgroupfs
```

| | |
|---|---|
| critical → `Limit applied` | **3.7 s** |
| `cpu.max` / `memory.high` | `180000 100000` / 441 MiB |
| left critical | 3.2 s after the limit |
| memory after the limit | 94% → 92% → 88% → 83% → 82%, then steady at 81–82% |
| other hogs limited? | no — the five others were left alone |
| unexpected limits | none |

A small app was limited — which the per-app rule alone would have refused — and **one**
limit was enough to take the machine out of `critical` and keep it out.

**What the log shows about the first pass.** The candidate list is sampled while the hogs are
still growing, so at the moment of `critical` it held one hog and four ordinary processes —
none large, and not adding up to half of memory. SmarTune limited nothing then: the desktop
shell, the remote-desktop daemon and the other small processes were all passed over. It took
a fresh sample, and limited a hog on the next pass, 3.7 s after the level changed. When the
list already contains the hogs, as in §4, the first pass limits at once.

---

## 6. What the numbers show

**The limit lands in a few seconds at most, and it is the right app.** Critical to
`Limit applied` is 0.7–1.3 s in A1–A3 and 3.7 s in B. In every run exactly the hog was limited
and nothing else was (`unexpected: none`). The difference is the candidate list: when it
already contains the hog (§4) the first pass limits at once; when the aggregate rule has to find
the target among six look-alikes the list may have to be re-sampled once (§5).

**The time left is the pass interval, not the work.** The candidate list is ready before
critical arrives because the climb warms it, and the write takes milliseconds
(`Adjusting resources` → `Limit applied` is 0.1–0.2 s). What remains is ≈0.5 s between the
level change and the next balancer pass.

**One limit is usually enough, and the pacing keeps it that way.** In all four runs the
machine left `critical` 3.2–3.9 s after the limit, before the 5 s wait expired. That is
why the second hog is never limited — and why it must not be limited by reflex: a second
cap on a different app would be pure collateral.

**The kernel does the squeezing, not the cap on CPU.** `memory.high` at 10% of the working
set makes the hog reclaim into swap at the speed the disk allows; `cpu.max` (30% of the
share) slows how fast it can dirty memory again. Both are visible in the 11-s decay above.

**systemd lags on purpose.** `systemd record … now matches cgroupfs` comes ~19 s after the
limit, when the reclaim has finished. Until then `systemctl show` still reports the old
value; cgroupfs is what is in force.

---

## 7. Reproducing

```bash
# needs root (cgroupfs + the service log) and the `stress` package
sudo python3 balancer/test/stress_limit_scenario.py two       --yes --headroom-gb 0.6 --workers 10
sudo python3 balancer/test/stress_limit_scenario.py single    --yes
sudo python3 balancer/test/stress_limit_scenario.py aggregate --yes --mem-gb 4.4
python3 balancer/test/stress_limit_scenario.py two --dry-run     # show the plan only
```

`--headroom-gb` is the memory the hogs leave free (negative = overcommit into swap);
`--workers` is `stress --vm` workers per hog. On this 31 GB machine the defaults (−2.0, 2
workers) reach `critical`; `0.6` with 10 workers reproduces the fast climb above. Close what
you care about first — the machine is pushed to the edge; a watchdog kills the hogs when
`MemAvailable + SwapFree` drops below 1 GB, and the scopes are always stopped on exit.

The script prints, per hog, whether it was limited and after how long, anything *else* that
was limited, whether a limit was lifted early, and the SmarTune log lines in between.

In the service log:

| tag | what it tells you |
|---|---|
| `Memory climbing fast` / `entered the pre-OOM band` | the early warning that warms the candidate list |
| `Critical resolve: …` | which list is used: cached, stale, too old (older than 120 s, so a fresh sample is taken instead), or a blocking sample |
| `[auto-limit] skip '<app>': cpu …% / mem … GB is not a large consumer …` | why a candidate was passed over: it is neither large on its own nor part of a group of small apps that add up |
| `[auto-limit] no remaining candidate is above the per-app floor; backing off …` | nothing in the list was worth limiting; the next sample waits for the pacing interval |
| `[auto-limit] not limiting another app yet: …` | the pacing: why no further limit is taken |
| `Limit applied to … directly in cgroupfs` | what was written (`cpu.max`, `memory.high`) |
| `systemd record for … now matches cgroupfs` | systemd caught up after the reclaim |

---

## 8. Scope of these results

- **Platform and workload.** The runs use one 6-CPU, 31 GB machine and a synthetic workload:
  `stress --vm` allocates anonymous memory, which swap can take. The mechanism is the same on
  other hardware, but the absolute timings depend on how quickly the machine can reclaim and
  swap, so expect different numbers on different memory sizes, CPUs and storage.
- **Memory that cannot be reclaimed.** Memory held by a GPU or NPU, or locked in RAM, was not
  exercised. For such an app `memory.high` cannot lower its usage; what keeps SmarTune from
  limiting app after app while the pressure stays high is the pacing between limits (5, 15,
  45, then 120 s) and the per-app size rules, not any effect of the cap on that memory.
- **One limit was enough in every run.** The machine left `critical` before a second limit
  was due, so the longer waits between successive limits (15, 45 and 120 s) are by design
  and are not shown in these measurements.
- **Limits are lifted elsewhere.** These runs measure how a limit is applied. Lifting limits
  once pressure has stayed low, and when an app exits, is described in
  [`balancer.md`](balancer.md) and is not measured here.
- **The memory cap is deliberately strong.** An unmanaged app gets `memory.high` at 10% of
  its working set (`limit_policy.memory.rate.undefined`, adjustable). That is what ends the
  pressure within seconds, and it is why choosing the right app matters: the same cap on a
  desktop shell or a login session would make it unusable, so apps that are not large
  consumers are not limited unless they add up to a large share together.
