// Copyright (c) 2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0

#ifndef __COVERITY__
#include <uapi/linux/ptrace.h>
#include <linux/sched.h>
#else
#include "vmlinux.h"
#endif

#define COMM_LEN 32
#define MAX_FILE_LEN 64
#define KCOMM_LEN 16   // TASK_COMM_LEN: what the kernel keeps of a process name
#define SIGSTOP_NR 19

enum event_type {
    APP_START,   // retired: the execve-enter probe is gone; value kept so APP_EXEC/APP_EXIT stay put
    APP_EXEC,
    APP_EXIT
};

struct event_t {
    u32 pid;
    u32 type;  // APP_EXEC or APP_EXIT
    u32 held;  // APP_EXEC only: this task was SIGSTOPped here, in the kernel, before it ran
    char comm[COMM_LEN];
    char filename[MAX_FILE_LEN];
};

struct comm_key_t { char comm[KCOMM_LEN]; };

BPF_PERF_OUTPUT(events);

// In-kernel hold.  User space fills hold_comm with the lower-cased process names of
// the apps that may be held and flips hold_gate[0] to 1 while the system is critical.
// A matching exec is then stopped by the kernel itself, before the new image runs a
// single instruction -- no perf-buffer round trip, no pid to look up, no window in
// which it can fork.  User space owns the release (SIGCONT).
BPF_HASH(hold_comm, struct comm_key_t, u8, 256);
BPF_ARRAY(hold_gate, u32, 1);
// tgid -> ktime when stopped, until user space acknowledges the stop.  Whatever stays
// here is a task nobody is going to resume (event lost, handler failed); user space
// sweeps it.  Dropped when the task exits so a recycled pid never matches.
BPF_HASH(unacked, u32, u64, 4096);

static __always_inline void lower_comm(struct comm_key_t *key) {
    #pragma unroll
    for (int i = 0; i < KCOMM_LEN; i++) {
        char c = key->comm[i];
        if (c >= 'A' && c <= 'Z')
            key->comm[i] = c + 32;
    }
}

// Trace process exit
TRACEPOINT_PROBE(sched, sched_process_exit) {
    struct task_struct *task = (struct task_struct *)bpf_get_current_task();

    char comm[COMM_LEN];
    bpf_probe_read_kernel_str(&comm, sizeof(comm), task->comm);

    struct event_t event = {};
    u64 pid_tgid = bpf_get_current_pid_tgid();
    event.pid = pid_tgid >> 32;
    event.type = APP_EXIT;
    if (event.pid == (u32)pid_tgid)   // the thread-group leader: the stopped task itself
        unacked.delete(&event.pid);
    bpf_probe_read_kernel_str(&event.comm, sizeof(event.comm), comm);
    // For exit events, reuse comm as filename
    bpf_probe_read_kernel_str(&event.filename, sizeof(event.filename), comm);

    events.perf_submit(args, &event, sizeof(event));

    return 0;
}

// Trace process exec completion (after execve has committed).
TRACEPOINT_PROBE(sched, sched_process_exec) {
    struct event_t event = {};
    u64 pid_tgid = bpf_get_current_pid_tgid();

    event.pid = pid_tgid >> 32;
    event.type = APP_EXEC;
    bpf_get_current_comm(&event.comm, sizeof(event.comm));
    // Keep filename as comm for APP_EXEC; userspace will enrich with /proc cmdline.
    bpf_probe_read_kernel_str(&event.filename, sizeof(event.filename), event.comm);

    int zero = 0;
    u32 *gate = hold_gate.lookup(&zero);
    if (gate && *gate) {
        struct comm_key_t key = {};
        bpf_get_current_comm(&key.comm, sizeof(key.comm));
        lower_comm(&key);
        if (hold_comm.lookup(&key)) {
            // A child of a process with the same name (an Electron/Chrome helper
            // re-exec'ing the main binary) is part of an app that is already
            // being handled; only the main process is held.
            struct task_struct *task = (struct task_struct *)bpf_get_current_task();
            struct task_struct *parent = NULL;
            struct comm_key_t pkey = {};
            bpf_probe_read_kernel(&parent, sizeof(parent), &task->real_parent);
            if (parent)
                bpf_probe_read_kernel_str(&pkey.comm, sizeof(pkey.comm), parent->comm);
            lower_comm(&pkey);
            if (!hold_comm.lookup(&pkey)) {
                u64 now = bpf_ktime_get_ns();
                unacked.update(&event.pid, &now);
                if (bpf_send_signal(SIGSTOP_NR) == 0) {
                    event.held = 1;
                } else {
                    unacked.delete(&event.pid);
                }
            }
        }
    }

    events.perf_submit(args, &event, sizeof(event));

    return 0;
}
