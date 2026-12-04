// Copyright (c) 2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0

export interface ApiResponse<T> {
  retcode: number
  retmsg: string
  data: T
}

export interface CapabilitiesData {
  capabilities: number
  benchmark?: number
  diagnostics?: number
  /** 1 = the dashboard may stop this service (packaged deployments). */
  shutdown?: number
  /** Product version, e.g. "1.5.0". Absent on servers before 1.5. */
  version?: string
  /** Version of the client-facing REST surface used by the SDK and agents. */
  api_level?: number
}

export interface ShutdownStatus {
  available: boolean
  /** Work a stop right now would end or undo; empty when idle. */
  busy: string[]
}

export type DiagSeverity = 'info' | 'warning' | 'error' | 'critical'

// What an event does to its protection's resource-limit lifecycle, from the
// server's event catalog: a per-resource action, or a marker on the whole
// lifecycle. Null for every event outside a lifecycle.
export type DiagLifecycleAction =
  | 'applied' | 'recovered' | 'failed'
  | 'requires_verification' | 'cleared_by_reboot' | 'cleared_without_runtime_state'

export interface DiagEvent {
  event_id: string
  ts_utc: string
  severity: DiagSeverity | string
  category: string
  event_type: string
  summary: string
  source?: string | null
  service?: string | null
  app_id?: string | null
  job_id?: string | null
  impact?: string | null
  resource_type?: string | null
  protection_id?: string | null
  episode_id?: string | null
  lifecycle_action?: DiagLifecycleAction | null
  // Dashboard domain from the server's event catalog (or the custom rule that
  // wrote the event); null for an event type the catalog does not know.
  domain?: DiagEventCatalogEntry['domain'] | null
  attributes?: Record<string, unknown> | null
  acknowledged_at?: string | null
}

export interface DiagEventsData {
  events: DiagEvent[]
  count: number
  // Set with keep_important: some lower-severity events beyond `limit` were left out.
  truncated?: boolean
}

export interface DiagEventCatalogEntry {
  event_type: string
  label: string
  description: string
  domain: 'compute' | 'data-path' | 'services' | 'hardware' | 'platform' | 'other'
  configurable: boolean
  default_enabled: boolean
  lifecycle_action?: DiagLifecycleAction | null
}

// Settings field guidance from GET /monitor/config-hints (config/field_hints.py).
export interface ConfigHintPreset {
  label: string
  value: number
  desc: string
}

export interface ConfigFieldHint {
  kind: 'number' | 'preset'
  min?: number
  max?: number
  step?: number
  unit?: string
  integer?: boolean
  presets?: ConfigHintPreset[]
  custom?: boolean
  up: string
  down: string
  note?: string
  apply?: string
}

export interface ConfigHintsData {
  fields: Record<string, ConfigFieldHint>
  sections: Record<string, { restorable: boolean; keep?: string[] }>
  // API-shaped values from when the backend started, per restorable section.
  startup_defaults: Record<string, Record<string, unknown>>
  // True only in the installed package, which ships the factory copy of config.yaml.
  factory_available?: boolean
}

export type PressureGroup = 'system' | 'disk' | 'network'

export interface PressureTuningState {
  n: number
  can_relax: boolean
  can_tighten: boolean
}

export interface PressureTuningResult {
  group: PressureGroup
  state: PressureTuningState
  // Parameters whose value differs from the reference (factory), as a fraction.
  details: Array<{ path: string; label: string; offset: number }>
  // Every parameter the group's buttons control.
  controls: Array<{ path: string; label: string }>
  // Present when a step was requested: the proposed values by config path, and why a
  // parameter that could not move did not.
  values?: Record<string, number>
  notes?: string[]
  reference_source?: 'factory' | 'startup'
}

export interface ConfigRestoreResult {
  success: boolean
  results: Record<string, { ok: boolean; error?: string }>
}

export interface DiagEventCatalogData {
  events: DiagEventCatalogEntry[]
}

export interface DiagEventQuery {
  event_id?: string
  severity?: string
  category?: string
  source?: string
  event_type?: string
  app_id?: string
  job_id?: string
  impact?: string
  resource_type?: string
  protection_id?: string
  episode_id?: string
  keyword?: string
  from?: number
  to?: number
  limit?: number
  offset?: number
  // Return every warning+ event in range; `limit` then bounds only lower severities.
  keep_important?: boolean
}

export interface DiagLogRecord {
  ts_epoch: number
  ts_iso: string
  level: string
  source: string
  logger: string
  message: string
  service?: string | null
  app_id?: string | null
  job_id?: string | null
  fields?: Record<string, unknown> | null
}

export interface DiagLogQuery {
  source?: string | string[]
  from?: number
  to?: number
  level?: string
  job_id?: string
  boot_id?: string
  keyword?: string
  // journald scope: true (server default) = kernel ring buffer only.
  kernel_only?: boolean
  limit?: number
}

export interface DiagLogsData {
  records: DiagLogRecord[]
  sources: string[]
  // Sources that could not be read: their lack of records means nothing.
  failed_sources?: string[]
  available_sources: string[]
  truncated: boolean
  count: number
}

export interface DiagBoot {
  boot_id: string
  index: number | null
  first_ts: number | null
  last_ts: number | null
  running: boolean
  source?: string
}

export interface DiagBootsData {
  boots: DiagBoot[]
  sources: string[]
}

export interface DiagContextQuery {
  job_id?: string
  app_id?: string
  from?: number
  to?: number
  findings_only?: boolean
}

export interface DiagFinding {
  id: string
  title: string
  severity: DiagSeverity | string
  confidence: number
  category: string
  observation: string
  related_event_ids: string[]
  recommendations?: string[]
  validation_steps?: string[]
  time_window?: { from?: number | null; to?: number | null } | null
}

export interface DiagMonitorSample {
  collected_at?: string | null
  ts_epoch: number
  data?: Record<string, unknown> | null
}

export interface DiagMonitorMetricsData {
  monitor: { series: DiagMonitorSample[]; count: number }
}

export interface DiagResourceUtilization {
  label: string
  value: number
  peak: number
  count: number
}

export type DiagPressureLevel = 'low' | 'medium' | 'high' | 'critical'

export interface DiagResourceTrendPoint {
  ts_epoch: number
  values: Record<string, number>
  /** Worst pressure level in the bucket, keyed by System / Disk / Network. */
  pressure?: Record<string, DiagPressureLevel>
}

export interface DiagResourceUtilizationData {
  monitor: { resources: DiagResourceUtilization[]; trend: DiagResourceTrendPoint[]; count: number }
}

export interface DiagContextData {
  scope: { kind: string; value: string | null }
  window: { from: number | null; to: number | null }
  boot_id: string | null
  events: DiagEvent[]
  control_actions: DiagEvent[]
  concurrent_jobs: string[]
  alerts: DiagAlert[]
  metrics: {
    // detail "summary" (default): at most 240 points with cpu / memory /
    // pressure / disk-pressure fields, worst value per bucket; sampled_from is
    // the raw sample count. Request detail=full for the raw snapshots.
    monitor: { series: DiagMonitorSample[]; count: number; detail?: 'summary'; sampled_from?: number; step_seconds?: number }
    benchmark: {
      kpi: Record<string, unknown> | null
      series: unknown[]
      run: string | null
      // Where the summary below came from: the live artifact tree ("disk"), or
      // the copy frozen on the job's completion event ("persisted") because the
      // tree was deleted from the Results tab. null when nothing was found.
      source?: 'disk' | 'persisted' | null
      // Compact, self-contained KPI summary, the same shape from either source.
      summary?: DiagBenchSummary | null
    }
    window: { from: number | null; to: number | null }
  }
  logs: DiagLogsData
  findings: DiagFinding[]
}

// One measured case of a persisted benchmark summary. Mirrors
// benchmark/service/results.result_snapshot.
export interface DiagBenchCase {
  case: string
  model: string
  device: string
  precision: string
  status: string
  metrics: Record<string, number>
  failure_reason?: string | null
}

// The KPI numbers of a finished benchmark job, condensed so they outlive the
// on-disk run directory. Rendered in the investigation drawer.
export interface DiagBenchSummary {
  run_name: string
  counts: { ok: number; failed: number }
  meta: { ov: string[]; devices: string[]; backends: string[] }
  cases: DiagBenchCase[]
  metrics: BenchMetricMeta[]
  primary_metric?: string | null
}

export type DiagControlLifecycleStatus =
  | 'active'
  | 'recovered'
  | 'failed'
  | 'cleared_by_reboot'
  | 'cleared_without_runtime_state'
  | 'requires_verification'

export interface DiagControlLifecycle {
  protection_id: string
  status: DiagControlLifecycleStatus | string
  started_at: string | null
  last_updated_at: string | null
  app_id: string | null
  source: string | null
  boot_id: string | null
  applied_resources: string[]
  recovered_resources: string[]
  failed_resources: string[]
  active_resources: string[]
  cgroups?: string[]
  events: DiagEvent[]
}

export interface DiagControlLifecyclesData {
  lifecycles: DiagControlLifecycle[]
  count: number
}

export interface DiagControlLifecycleQuery {
  from?: number
  to?: number
  app_id?: string
  protection_id?: string
  limit?: number
  offset?: number
}

export interface DiagAlert {
  // Set for a closed occurrence; a dedup_key can have several in history.
  episode_id?: string | null
  dedup_key: string
  first_fired_at: string
  last_fired_at: string
  fire_count: number
  last_event_id: string | null
  acknowledged_at: string | null
  silenced_until: string | null
  silence_reason: string | null
  status: 'active' | 'resolved' | string
  resolved_at: string | null
  resolved_event_id: string | null
  // What closed the occurrence, recorded when it closed (absent while open and
  // on occurrences closed before the server recorded it).
  resolved_reason?: DiagAlertResolvedReason | null
  scope: string | null
  severity: DiagSeverity | string
  event_type: string
  summary: string | null
  // How this alert closes: acknowledged, after a quiet period, or on a recovery event.
  close_mode?: 'ack' | 'quiet' | 'recovery' | null
}

export interface DiagAlertOccurrencesData {
  events: DiagEvent[]
  count: number
  // More detections matched than were returned.
  truncated: boolean
}

// Whether the log detector can read a source; epoch seconds.
export interface DiagSourceHealth {
  source: 'journal' | 'smartune' | string
  last_ok: number | null
  failing_since: number | null
  last_error: string | null
  consecutive_failures: number
}

// Is the background event writer keeping up (GET /diag/sources).
export interface DiagWriterStats {
  mode: 'background' | 'inline'
  queued: number
  capacity: number | null
  submitted: number
  completed: number
  failed: number
  dropped: number
  last_drop_at: string | null
}

// Event writes the database refused, from any producer (GET /diag/sources).
export interface DiagStorageStats {
  failed: number
  last_failed_at: string | null
  last_failed_type: string | null
  last_status: string | null
}

export interface DiagSourcesData {
  sources: DiagSourceHealth[]
  writer?: DiagWriterStats
  storage?: DiagStorageStats
}

export type DiagAlertResolvedReason =
  | 'acknowledged' | 'recovered' | 'expired' | 'operator_closed' | 'cleared_by_reboot'

export interface DiagAlertsData {
  alerts: DiagAlert[]
  count: number
}

// One alert policy from GET /diag/alert-policies: a built-in event type or a
// custom rule whose alert is on.
export interface DiagAlertPolicy {
  event_type: string
  label: string
  source: 'builtin' | 'custom_rule'
  severity: DiagSeverity
  close_mode: 'ack' | 'quiet' | 'recovery' | null
  ttl_seconds: number | null
  resolved_by: string[]
  escalation: {
    escalate_to: DiagSeverity
    threshold: number
    window_seconds: number
    attribute: string | null
    attribute_threshold: number | null
  } | null
  description: string
  // One line each: what will close an open alert, what closed a closed one.
  closes_when: string
  closed_because: string
}

export interface DiagAlertPoliciesData {
  policies: DiagAlertPolicy[]
  // Repeat detections of one alert notify again only after this long.
  cooldown_seconds: number
}

export interface DiagDigest {
  period: {
    kind: 'day' | 'week' | 'boot' | 'range' | string
    from: number | null
    to: number | null
    boot_id: string | null
  }
  generated_at: string
  event_stats: {
    total: number
    by_severity: Record<DiagSeverity, number>
  }
  alert_summary: DiagAlert[]
  range_alerts: DiagAlert[]
  config_changes: Array<{ revision_id?: string; [key: string]: unknown }>
  benchmark_regressions: unknown[]
  active_alerts: DiagAlert[]
  comparison?: {
    // null when the previous period is older than the retention window.
    previous_period?: {
      total: number
      by_severity: Record<DiagSeverity, number>
    } | null
    unavailable_reason?: 'outside_retention'
  } | null
  // What the numbers can cover: events older than retained_from are gone.
  coverage?: {
    retention_days: number
    retained_from: number
    complete: boolean
    alerts_truncated: boolean
  } | null
}

export interface DiskDeviceData {
  utilization: number
  is_busy: boolean
  read_kb_per_sec: number
  write_kb_per_sec: number
  read_iops?: number
  write_iops?: number
  total_size_gb?: number | null
  used_size_gb?: number | null
  free_size_gb?: number | null
  usage_percent?: number | null
}

export interface DiskData {
  disk_io: Record<string, DiskDeviceData>
  is_stressed?: boolean
  stressed_disks?: string[]
  busy_disks?: string[]
  total_disks?: number
  busy_ratio?: number | null
  busy_pct?: number | null
  busy_level?: string
  // PSI-gated disk-IO pressure severity (0-100), separate from busy_pct (breadth).
  pressure_pct?: number | null
}

export interface PressureData {
  cpu?: number
  memory?: number
  io?: number
  level?: string
  score?: number
  is_disk_io_stressed?: boolean
  network_rx?: number
  network_tx?: number
  network_busy_nics?: string[]
  network_total_nics?: number
  network_busy_ratio?: number | null
  network_busy_pct?: number | null
  network_pressure_level?: string
  network_pressure_pct?: number | null
  network_worst_nic?: string | null
  network_worst_direction?: string | null
  // Per-NIC, per-direction pressure diagnostics (why a direction is under pressure).
  network_interfaces?: Record<string, NetworkInterfacePressure>
}

// One direction's (rx or tx) pressure breakdown, all percent-scaled. Fields specific to
// a direction (hw_overflow/softnet on rx, fifo on tx) are optional so the other omits them.
export interface NetworkDirectionPressure {
  util_pct?: number
  distress_pct?: number
  score_pct?: number
  drop_ratio_pct?: number
  hw_overflow_ratio_pct?: number
  softnet_squeeze_ratio_pct?: number
  softnet_drop_ratio_pct?: number
  fifo_ratio_pct?: number
  collective_harm_pct?: number
  level?: string
  reason?: string | null
}

export interface NetworkInterfacePressure {
  rx?: NetworkDirectionPressure
  tx?: NetworkDirectionPressure
}

// Coarse control state that drives the unified management table's interaction
// (tag colour + button gating). The "partially restored" middle state is NOT an
// enum value -- it rides along under EffectiveControl / auto_detail for display
// only, since a half-relaxed auto limit is still auto-owned and stays locked.
export type ControlStatus = 'NORMAL' | 'MANUAL_LIMITED' | 'AUTO_LIMITED'

// The limit kept multi-dimensional on purpose (never collapsed to one percent):
// CPU/memory travel together; disk-IO is its own channel with the exact disk set
// it was written to (empty = every disk).
export interface EffectiveControl {
  cpu_mem: { limited: boolean; cpu_rate?: number | null; mem_rate?: number | null }
  disk_io: {
    limited: boolean
    disks: string[]
    read_mb_s?: number | null
    write_mb_s?: number | null
    read_iops?: number | null
    write_iops?: number | null
  }
}

export type CpuAffinityClass = 'p' | 'e' | 'lpe' | 'custom' | 'restore' | 'status'

export interface CpuAffinityPayload {
  app_id: string
  class: CpuAffinityClass
  cpus?: string
  target_cgroups?: string[]
}

// One cgroup of the app.  cpus: effective list; configured: raw cpuset.cpus ('' = inherit);
// original: what Restore puts back, null when SmarTune has not pinned it (bound=false), in
// which case a non-empty `configured` was set outside SmarTune and Restore leaves it alone.
export interface CpuAffinityCgroup {
  cgroup: string
  cpus: string | null
  configured: string | null
  bound: boolean
  original: string | null
}

// classes: core classes present on this machine -> cpu list, e.g. { p: '0-1', lpe: '2-5' }.
export interface CpuAffinityStatus {
  classes: Record<string, string>
  cgroups: CpuAffinityCgroup[]
  // Last successfully applied selection for this app (kept by the server, shared by all clients).
  last: { class: string; cpus: string } | null
}

// Device-level frequency limits (Control Center / Device Control).  Per device, not per app.
// One unit is a cpufreq policy (cores sharing a policy move together) or a GPU gt; every
// frequency is in MHz.  min/max are what the device is limited to now; original_* is what
// Restore puts back, null when SmarTune has not limited the unit.
export interface FreqUnit {
  id: string
  kind: 'cpu' | 'gpu'
  label: string
  group: string
  hw_min_mhz: number
  hw_max_mhz: number
  min_mhz: number
  max_mhz: number
  cur_mhz: number | null
  limited: boolean
  original_min_mhz: number | null
  original_max_mhz: number | null
  driver: string | null
  // CPU only: the cpus of this policy and their core class ('p' | 'e' | 'lpe' | 'mixed' | '').
  cpus?: number[]
  core_class?: string
}

export interface FreqStatus {
  units: FreqUnit[]
}

export interface FreqSetPayload {
  units: string[]
  min_mhz: number
  max_mhz: number
}

export interface LimitSnapshotData {
  limited: boolean
  source: 'auto' | 'manual' | null
  control_status: ControlStatus
  effective_app_id?: string
  pids: number[]
  cgroups: string[]
  limit_parts?: { cpu_mem_limited?: boolean; io_limited?: boolean }
  effective?: EffectiveControl | null
}

// Pressure detail attached only to AUTO_LIMITED rows, for the drawer.
export interface AutoControlDetail {
  limit_reason: AutoLimitReason
  pressure_level: string
  // Which channel already had its staged relaxation. sys=CPU/mem, disk_io=IO.
  partial_parts: { sys?: boolean; disk_io?: boolean }
}

export interface AppInfo {
  app_id: string
  app_name: string
  cpu_usage: number
  memory_mb: number
  io_read_rate: number
  score?: number
  priority?: string
  network_priority?: string
  status?: string
  controlled?: boolean
  remark?: string
  cmdline?: string
  cgroup?: string
  process_names?: string[]
  bpf_name?: string[]
  is_running?: boolean
  is_pending?: boolean
  // Known to the database but no longer listed in config.yaml's controlled_apps
  // (its entry was deleted by hand). Selectable in "Option 2", which restores
  // the config entry from the snapshot stored on the row.
  previously_managed?: boolean
  app_summary_status?: 'Limited' | 'Partial Limited' | 'Not Limited' | 'No Running Process'
  runtime_hint?: 'Running' | 'Stopped' | 'Pending'
  process_status_rows?: ProcessStatusRow[]
  // Unified control contract (see backend get_controlled_app / _entry_control_view).
  control_status?: ControlStatus
  effective?: EffectiveControl | null
  auto_detail?: AutoControlDetail | null
  // Cgroups recorded when the active limit was applied. Unlike process_status_rows,
  // this remains available when a live process scan cannot find the process yet.
  limited_scopes?: string[]
  // Manual Freeze (cgroup.freeze) is active; frozen_at is epoch seconds.
  frozen?: boolean
  frozen_at?: number | null
  // cpuset.cpus.effective lists the app's cgroups are pinned to by CPU Affinity; empty = not pinned.
  cpu_affinity?: string[]
}

export interface ProcessStatusRow {
  key: string
  pid?: number | null
  process_name: string
  cmdline?: string
  // Processes the app's identity matched in this cgroup, each under the configured
  // name it matched; scope_processes is every member of the cgroup.
  app_processes?: ScopeProcess[]
  scope_processes?: ScopeProcess[]
  cgroup?: string
  runtime_status: 'Running' | 'Stopped' | 'Pending'
  limit_status: 'Limited' | 'Not Limited' | 'N/A'
  applied_at?: number | null
  note?: string
}

export interface ScopeProcess {
  pid: number
  process_name: string
  cmdline?: string
}

export interface AppResourceEntry {
  app_id: string
  app_name: string
  pid: number
  pids?: number[]         // all PIDs of the app; kill/suspend act on the whole set
  process_name: string
  cmdline: string
  status?: string         // representative status; 'stopped' when any PID is suspended
  is_self?: boolean       // any PID belongs to SmartTune itself — never signal
  balancer_candidate?: boolean  // false for shells / self — hides "Add to balancer"
  cpu_usage: number       // fraction of total CPU capacity (0-1)
  memory_mb: number       // resident memory in MB
  io_read_rate: number    // MB/s
  io_write_rate: number   // MB/s
  score: number
  gpu_util: number        // peak GPU engine utilisation % (0-100); 0 when GPU not in use
  gpu_mem_mb: number      // GPU memory used in MB (drm-memory-* from /proc fdinfo)
  npu_mem_mb?: number     // NPU buffers the app holds, MB (drm-resident-memory, system memory); not part of the score
}

export interface AppResourceStatsData {
  apps: AppResourceEntry[]
}

export interface AppDiskIoEntry {
  pid: number
  pids?: number[]         // all PIDs of the app; kill/suspend act on the whole set
  name: string
  app_name: string
  cmdline: string
  status?: string         // representative status; 'stopped' when any PID is suspended
  is_self?: boolean       // any PID belongs to SmartTune itself — never signal
  balancer_candidate?: boolean  // false for shells / self — hides "Add to balancer"
  io_read_rate: number    // MB/s
  io_write_rate: number   // MB/s
  io_read_iops: number    // device requests/s (cgroup io.stat rios, not a syscall count)
  io_write_iops: number   // device requests/s (cgroup io.stat wios, not a syscall count)
  io_per_disk?: Record<string, DiskIoRates>  // per whole disk; partitions fold into the parent
  score: number
}

export interface DiskIoRates {
  read_mb_s: number
  write_mb_s: number
  read_iops: number
  write_iops: number
}

export interface AppDiskIoStatsData {
  apps: AppDiskIoEntry[]
}

export interface ProcessEntry {
  pid: number
  name: string
  username: string
  uid: number | null
  cpu_percent: number
  memory_percent: number
  mem_rss_kb: number
  mem_shared_kb: number
  status: string
  create_time: number | null
  cgroup: string
  cmdline: string
  // Present only when fetched with gpu=1 and the PID holds a GPU fd.
  // Keyed by PCI address (drm-pdev); mapped to igpu/dgpu labels client-side.
  gpu_devices?: Record<string, { gpu_util: number; gpu_mem_mb: number }>
  // Present only when fetched with npu=1 and the PID holds an NPU fd: MB of NPU
  // buffers held (drm-resident-memory), not whether it is running on the NPU.
  npu_mem_mb?: number
  // Present only when fetched with io=1; bytes/s over the polling interval.
  io_read_rate?: number
  io_write_rate?: number
  // SmartTune's own processes — never offered for balancer management or kill.
  is_self?: boolean
  // False for shells / blacklisted daemons / self — hides "Add to balancer".
  balancer_candidate?: boolean
}

export interface ProcessListData {
  count: number
  processes: ProcessEntry[]
}

export interface ProcessDetailData {
  pid: number
  name: string
  exe: string
  cwd: string
  username: string
  status: string
  ppid: number | null
  num_threads: number | null
  num_fds: number | null
  nice: number | null
  create_time: number | null
  cmdline: string
}

export type AppListData = AppInfo[]

// Which channel drove an auto limit. The combined policy caps both off one signal,
// so everything it limits reports 'system_pressure'.
export type AutoLimitReason = 'system_pressure' | 'disk_pressure'

// One app the balancer is auto-limiting. No restore deadline: recovery waits for
// pressure to ease and then runs in stages.
export interface AutoLimitedApp {
  app_id: string
  effective_app_id: string
  app_name: string
  priority: string
  is_controlled: boolean
  status: 'limited' | 'partially_restored'
  limit_reason: AutoLimitReason
  // The channel's level when the limit landed. The UI shows the current level instead
  // (pushed over SSE) and falls back to this before the first push.
  pressure_level: string
  limited_at: number | null
  limit_parts: { cpu_mem_limited?: boolean; io_limited?: boolean }
  cgroups: string[]
  // Live process details grouped by the limited cgroup. This is especially
  // important for unregistered apps, which have no controlled-app snapshot.
  scope_processes?: Record<string, ScopeProcess[]>
  pids: number[]
  representative_pid?: number | null
  // Unified control contract, aligned with AppInfo so the merged table renders
  // both sources through one code path. Always 'AUTO_LIMITED' for these rows.
  control_status?: ControlStatus
  effective?: EffectiveControl | null
  auto_detail?: AutoControlDetail | null
}

// List + current levels in one response, so the tab needs a single request on open.
export interface AutoLimitedAppsData {
  apps: AutoLimitedApp[]
  sys_pressure_level: string
  disk_pressure_level: string
}

// An app the user restored by hand and thereby opted out of auto-limiting. 'app' covers
// every instance of a controlled app; 'instance' covers one cgroup, so siblings of the
// same name stay throttleable. Cleared when the service restarts.
export interface AutoLimitExclusion {
  key: string
  kind: 'app' | 'instance'
  // Why the app is exempt: hand-restored from an auto limit ("user_restore"), or
  // claimed by a manual limit ("manual_limit"). The Excluded tab shows only the former;
  // manual-limit exemptions are represented by their row under Manual Control.
  reason: 'user_restore' | 'manual_limit'
  app_id: string
  app_name: string
  priority: string
  cgroups: string[]
  excluded_at: number
}

export type AutoLimitExclusionsData = AutoLimitExclusion[]

export interface SetControlPayload {
  app_id: string
  app_name: string
  priority: string
  network_priority?: string
  controlled: boolean
  remark: string
  cmdline: string
  cgroup: string
}

export interface AppIdPayload {
  app_id: string
  app_name: string
}

export interface SetPriorityPayload {
  app_id: string
  priority: string
}

export interface SetNetworkPriorityPayload {
  app_id: string
  network_priority: string
}

// "Add Application" wizard ------------------------------------------------
// Mirrors balancer/monitor/app_discovery.py::Candidate / ExtractResult and
// the /app/discover_search, /app/discover_extract, /app/wizard_commit
// endpoints in BalanceService.py.
export interface DiscoverCandidate {
  pid: number
  comm: string         // /proc/<pid>/comm — same 15-byte truncation BPF reports
  process_name?: string
  exe: string          // readlink /proc/<pid>/exe (full path, may be empty)
  cmdline: string      // nul-joined cmdline rendered with spaces
  cgroup_unit: string  // systemd unit/scope (or "")
  ppid: number
  score: number        // ranking hint; higher = more likely user-launched
}

export interface DiscoverSearchData {
  count: number
  candidates: DiscoverCandidate[]
}

export interface DiscoverExtractData {
  bpf_name: string[]
  process_names: string[]
  commandline: string[]
  cgroup_ids?: string[]
  id_suggestion: string
}

export interface WizardCommitPayload {
  name: string
  id: string
  priority: string
  remark: string
  commandline: string
  bpf_name: string[]
  process_names: string[]
}

export interface WizardCommitData {
  name: string
  id: string
}

export interface ResourceLimitPayload {
  app_id: string
  app_name: string
  priority: string
  target_cgroups?: string[]
  limit_overrides?: {
    cpu?: {
      enabled: boolean
      rate?: number
    }
    memory?: {
      enabled: boolean
      rate?: number
    }
    disk_io?: {
      enabled: boolean
      rate?: {
        write: number
        read: number
        write_iops: number
        read_iops: number
      }
    }
  }
}

export interface ResourceLimitProfileData {
  cpu: {
    enabled: boolean
    value: number
    min: number
    max: number
    options?: number[]
  }
  memory: {
    enabled: boolean
    value: number
    min: number
    max: number
    options?: number[]
  }
  disk_io: {
    enabled: boolean
    is_io_limit?: boolean
    write: { value: number; min: number; max: number }
    read: { value: number; min: number; max: number }
    write_iops: { value: number; min: number; max: number }
    read_iops: { value: number; min: number; max: number }
  }
  process_names?: string[]
  cgroup_ids?: string[]
  target_processes?: Array<{ pid: number; name?: string }>
}

export interface PackageInfo {
  installed: boolean
  version: string | null
  raw: string | null
}

/**
 * Per-card memory from monitor/metrics/gpu_info.py get_gpu_vram(). For a dGPU,
 * total/used/usage_percent are its VRAM. For an iGPU they are whole-system
 * memory; an Xe iGPU also carries gpu_* fields for the GPU's own share of it
 * (null when the monitor lacks privilege). i915 iGPUs have no gpu_* fields.
 */
export interface GpuVramEntry {
  total_bytes: number | null
  used_bytes: number | null
  usage_percent: number | null
  pci_slot?: string | null
  gpu_total_bytes?: number | null
  gpu_used_bytes?: number | null
  gpu_usage_percent?: number | null
}

export interface StaticInfoData {
  collected_at: string
  host?: {
    hostname: string | null
    boot_time: number | null
  }
  bios: {
    version: string | null
  }
  os: {
    version: string | null
  }
  driver: {
    kernel_version: string | null
    kernel_cmdline: string | null
    guc_fw?: { driver: string; firmware: string; version: string; status: string | null }[]
    huc_fw?: { driver: string; firmware: string; version: string; status: string | null }[]
    mesa: PackageInfo
    opencl: PackageInfo
    level_zero: PackageInfo
    media: PackageInfo
    npu_fw: string | null
  }
  cpu: {
    model_name: string | null
    platform_name?: string | null
    core_count: {
      logical: number | null
      physical: number | null
    }
    freq_mhz: {
      min_mhz: number | null
      max_mhz: number | null
      base_mhz?: number | null
      per_core_mhz: Array<number | null>
      p_core_freq_mhz?: { min_mhz: number | null; max_mhz: number | null } | null
      e_core_freq_mhz?: { min_mhz: number | null; max_mhz: number | null } | null
      lpe_core_freq_mhz?: { min_mhz: number | null; max_mhz: number | null } | null
    }
  }
  memory: {
    ddr_speeds: string[]
    total_gb: number | null
    swap_total_gb?: number | null
    // Theoretical peak DRAM bandwidth in GB/s (from DMI); null without root/DMI.
    max_bandwidth_gb_s?: number | null
    devices?: {
      total_slots: number | null
      populated: number
      channels?: number | null
      devices: Array<{
        locator: string | null
        bank_locator?: string | null
        size_gb: number | null
        type: string | null
        speed: string | null
        configured_speed: string | null
        form_factor: string | null
        manufacturer: string | null
        part_number: string | null
      }>
    }
  }
  network: {
    nic_count: number
    network_speeds_mbps: Record<string, number>
    network_peak_mbps: number | null
    primary_interface: string
    valid_nics: Array<{ name: string; speed_mbps: number; ipv4?: string[]; ipv6?: string[] }>
  }
  disk: {
    device_count: number
    total_size_bytes: number | null
    total_size_gb: number | null
    devices: Array<{
      name: string
      size_bytes: number | null
      size_gb: number | null
    }>
  }
  gpu: {
    names: string[]
    count: number
    engines: Record<string, string[]>
    freq_bounds_mhz: Record<string, { min_mhz: number | null; max_mhz: number | null }>
    gt_freq_bounds_mhz?: Record<string, {
      gt0?: { min_mhz: number | null; max_mhz: number | null }
      gt1?: { min_mhz: number | null; max_mhz: number | null }
    }>
    vram: Record<string, GpuVramEntry>
    pcie: Record<string, { current_speed: string | null; current_width: string | null; max_speed: string | null; max_width: string | null }>
    eu_count?: Record<string, number | null>
    topology?: Record<string, GpuTopology>
    pci_addresses?: Record<string, string>
    pci_ids?: Record<string, string>
    driver_names?: Record<string, string | null>
  }
  npu: {
    names: string[]
    freq_bounds_mhz: Record<string, { min_mhz?: number | null; max_mhz: number | null }>
    pciid?: string | null
    driver_version?: string | null
  }
}

export interface GpuTopology {
  eu_count: number | null
  xe_core_count: number | null
  eu_simd_width: 8 | 16 | null
}

export interface ToolOutput {
  available: boolean
  raw: string | null
  error: string | null
}

export interface GpuUsageFreq {
  name: string
  min_mhz: number | null
  cur_mhz: number | null
  act_mhz: number | null
  max_mhz: number | null
  rc6_pct: number | null
  throttled: boolean
  throttle_reasons: string[]
}

export interface GpuUsageDevice {
  pci_dev: string | null
  dev_type: string | null
  drv_name: string | null
  engines: string[]
  freqs: GpuUsageFreq[]
  power_w: {
    gpu: number | null
    pkg: number | null
    card?: number | null
  }
  engine_util: Record<string, number | null>
  utilization?: number | null
}

export interface GpuUsageParsed {
  timestamp: number | null
  version: string | null
  devices: GpuUsageDevice[]
}

export interface GpuUsageOutput {
  available: boolean
  raw: string | null
  error: string | null
  parsed: GpuUsageParsed | null
}

export interface DynamicInfoData {
  collected_at: string
  monitored_sections_updated_at?: number
  // Present only while a measured benchmark run holds quiet mode. The payload is
  // then whatever was last cached rather than a fresh collection -- the endpoint
  // refuses to query hardware while the gate is up -- so a reader must say so
  // instead of drawing it as current. `cached_at` is null for a section that was
  // never cached (monitor_api.py _respond_dynamic_* ).
  quiet_mode?: { active: boolean; cached_at: number | null }
  cpu: {
    usage_total: number | null
    // System-wide share of CPU time spent idle with I/O outstanding (top's "wa").
    // Optional: snapshots taken before it was collected do not carry it.
    iowait_total?: number | null
    per_core_usage: number[]
    per_core_freq_mhz: Array<number | null>
    p_core_usage: number | null
    e_core_usage: number | null
    lpe_core_usage: number | null
    p_core_freq_mhz: number | null
    e_core_freq_mhz: number | null
    lpe_core_freq_mhz: number | null
    p_core_indices: number[]
    e_core_indices: number[]
    lpe_core_indices: number[]
    core_type_source: string
    temperature_c: number | null
    pkg_power_w: number | null
    per_core_temperature_c?: Array<number | null>
  }
  memory: {
    usage_percent: number | null
    total_gb: number | null
    available_gb: number | null
    swap_total_gb: number | null
    swap_used_gb: number | null
    swap_usage_percent: number | null
    // Live DRAM bandwidth (SoC PMT telemetry, else uncore IMC counters; see
    // `source`). All null when neither is available or on the first sample
    // (needs a delta). usage_percent is the
    // live total as a fraction of the DMI ceiling (static max_bandwidth_gb_s).
    bandwidth?: {
      total_gb_s: number | null
      read_gb_s: number | null
      write_gb_s: number | null
      usage_percent: number | null
      // Where total/read/write came from: SoC PMT telemetry or the uncore IMC
      // PMU. Both count at the memory controller. Null when neither is available.
      source?: 'pmt' | 'imc' | null
      // CPU/GPU egress bandwidth from SoC PMT telemetry: traffic leaving each
      // device toward memory, before the SoC memory-side cache. Part of it hits
      // that cache, so cpu + gpu can exceed total_gb_s (DRAM). Null where the
      // platform's PMT layout is unknown.
      devices?: {
        cpu_gb_s: number | null
        gpu_gb_s: number | null
      } | null
      // True when devices.gpu_gb_s is a coarse SoC-cache-based estimate
      // (heavy non-cached IO such as swap made the usual derivation unreliable).
      gpu_estimated?: boolean
      // Hit ratio (%) of the SoC memory-side cache, shared by CPU/GPU/NPU.
      // Null where the platform has no such counters.
      soc_cache_hit_percent?: number | null
      // Same cache in absolute terms: traffic it served (hit) / fetched from DRAM (miss).
      soc_cache_hit_gb_s?: number | null
      soc_cache_miss_gb_s?: number | null
    } | null
  }
  pressure: PressureData
  network: {
    interfaces: Record<string, { rx_bytes_per_sec: number; tx_bytes_per_sec: number }>
    total: { rx_bytes_per_sec: number; tx_bytes_per_sec: number }
  }
  disk: DiskData
  gpu: {
    vram: Record<string, GpuVramEntry>
    gpu_usage: GpuUsageOutput
  }
  npu: {
    npu_smi: ToolOutput
  }
}

export type HistorySnapshotType = 'static' | 'dynamic' | 'all'

export interface HistorySnapshotItem {
  id: number
  snapshot_type: 'static' | 'dynamic'
  source: string
  collected_at: string | null
  create_time: number
  update_time: number
  create_date: string | null
  update_date: string | null
  data: StaticInfoData | DynamicInfoData | Record<string, unknown> | string | null
}

export interface HistoryData {
  snapshot_type: HistorySnapshotType
  limit: number
  start_time?: number | null
  end_time?: number | null
  // Server-side "now" at the moment of this query, in unix seconds.
  // The UI uses this to detect client/server clock skew rather than trusting
  // Date.now() on a possibly-misconfigured client.
  server_time?: number
  count: number
  items: HistorySnapshotItem[]
}

export interface HistoryQueryOptions {
  snapshotType?: HistorySnapshotType
  limit?: number
  startTime?: number | null
  endTime?: number | null
  // Preset window length in seconds.  When set (and startTime/endTime are
  // omitted) the server anchors the window to its own clock, immune to a
  // skewed client wall clock.  Per-client value: a tab choosing 1 h does not
  // affect another tab still on 15 min.
  rangeSeconds?: number | null
}

export interface HistoryRetentionData {
  retention_days: number
  default_days: number
  min_days: number
  max_days: number
  updated_at?: number
}

export interface WeightsTopData {
  cpu: number
  memory: number
  gpu: number
  updated_at?: number
}

export interface PassiveControlData {
  enabled: boolean
  updated_at?: number
}

export interface MonitoredSectionsData {
  sections: string[]
  configured_sections: string[] | null
  all_sections: string[]
  updated_at?: number
}

export interface CollectionData {
  regular_update_sys_pressure_time: number
  updated_at?: number
}

// System-pressure tuning grouped as one settings card: level cut-offs, resource
// weights, and the memory-discount gate steepness.
export interface SystemPressureData {
  thresholds: { low: number; medium: number; high: number; critical: number }
  weights: { cpu: number; memory: number; io: number }
  mem_gate_steepness: number
  memory_busy_threshold: number
  cpu_busy_threshold: number
  updated_at?: number
}

export type LimitPriority = 'high' | 'medium' | 'low' | 'undefined'

export interface LimitRates {
  high?: number
  medium?: number
  low?: number
  undefined?: number
}

export interface DiskIoRateFields {
  write?: number
  read?: number
  write_iops?: number
  read_iops?: number
}

// Media classes the backend recognises (monitor/disk_pressure.py MEDIA_CLASSES).
export type DiskMedia = 'nvme' | 'sata_ssd' | 'mmc' | 'hdd' | 'usb' | 'unknown'

export interface DiskCandidateFloor {
  mb_s?: number
  iops?: number
}

export interface LimitPolicyData {
  policy: string
  cpu: { enabled: boolean; rate: LimitRates }
  memory: { enabled: boolean; rate: LimitRates }
  disk_io: {
    enabled: boolean
    rate: Partial<Record<LimitPriority, DiskIoRateFields>>
    // `rate` above is calibrated for NVMe; these two re-express it per media class --
    // media_scale shrinks the cap, candidate_floor is the "heavy enough to be worth
    // capping" bar an app has to clear on that disk.
    media_scale?: Partial<Record<DiskMedia, number>>
    candidate_floor?: Partial<Record<DiskMedia, DiskCandidateFloor>>
  }
  updated_at?: number
}

export type SaveResult<TOk> =
  | { status: 'ok'; data: TOk }
  | { status: 'conflict'; current: any; message: string }

// --- Benchmark (benchmark/service/) ---------------------------------------------------

export type BenchStage = 'build' | 'benchmark' | 'all'
export type BenchPrecision = 'fp16' | 'int8' | 'int4'
// Lowercase here and in result rows; the API accepts either and the pipeline
// spells them uppercase (benchmark/service/runner.py VALID_DEVICES).
export type BenchDevice = 'cpu' | 'gpu' | 'npu'
export type BenchJobStatus = 'running' | 'done' | 'failed' | 'cancelled'

// A background job: either the environment setup or a pipeline run. Both are
// reported with the same shape (benchmark/service/jobs.py Job.to_dict).
// One benchmark command the plan phase listed, keyed by case_key. The operator
// edits `command` in the review; `device` and `model` are the row's identity and
// are shown read-only (benchmark/service/runner.py plan_manifest).
export interface BenchPlanCommand {
  case_key: string
  model: string
  quant: string
  task: string
  device: string
  model_dir: string
  command: string
  // The parameter-sweep combination this case is (gen_wrapper.py). Absent from a
  // plan made by a pipeline older than sweeps.
  tool?: BenchTool | null
  variant_id?: string | null
  params?: Record<string, BenchParamValue>
  swept?: Record<string, BenchParamValue>
  // A combination that cannot run as configured (a parameter its task does not
  // take, a shape that disagrees with the batch size). It is skipped unless its
  // command is edited.
  errors?: string[]
  warnings?: string[]
}

/** How many times a run measures every case (benchmark/service/runner.py
 *  normalize_rounds): `sample_rounds` are the 1-based rounds the hardware sampler
 *  runs in full for; `warmup` adds an unreported round 0 first. */
export interface BenchRounds {
  rounds: number
  sample_rounds: number[]
  warmup: boolean
}

// --- benchmark parameters (benchmark/scripts/params/bench_params.py) --------

export type BenchTool = 'genai' | 'benchmark_app'
export type BenchParamValue = string | number | boolean

/** One tool's settings for a model. A list of more than one value is swept;
 *  parameters in one `zip` group advance together instead of multiplying. */
export interface BenchToolConfig {
  params: Record<string, BenchParamValue | BenchParamValue[]>
  zip?: string[][]
}

/** A model's settings per tool; only the section for the tool the router picks
 *  is used, so a model can carry both. */
export type BenchConfig = Partial<Record<BenchTool, BenchToolConfig>>

export interface BenchParamSpec {
  name: string
  flags: string[]
  type: 'int' | 'float' | 'str' | 'enum' | 'bool' | 'shape' | 'file'
  label?: string
  help?: string
  default?: BenchParamValue | null
  choices?: string[]
  min?: number
  max?: number
  pattern?: string
  // genai tasks it applies to; absent/null means every task.
  tasks?: string[] | null
  sweep?: boolean
  short?: string
  source?: string
  // Known only from the installed tool's parser, not the hand-written schema.
  advanced?: boolean
  // false: the installed tool no longer has it. null: not checked (the
  // OpenVINO version is not installed or could not be probed).
  available: boolean | null
  // What the tool itself falls back to when the flag is not passed. For the
  // help text only: it is never put on the command line.
  tool_default?: BenchParamValue
}

export interface BenchPromptFile {
  name: string
  tasks: string[] | null
}

export interface BenchParamSchema {
  tool: BenchTool
  ov: string | null
  probed: boolean
  probe_error: string | null
  source: string | null
  params: BenchParamSpec[]
  prompt_files: BenchPromptFile[]
  limits: { max_values: number; max_variants: number }
}

export interface BenchParamValidation {
  ok: boolean
  error: string | null
  variants: number
}

/** Which tool the router will give a model (scripts/routing/predict_bench_tool.py). */
export interface BenchToolPrediction {
  model: string
  // built: the router's own rules over the IR on disk. not_built: nothing is
  // downloaded yet, so there is no IR to route -- download first.
  source: 'built' | 'not_built'
  tool: string | null
  tools: string[]
  task: string | null
  // Each built precision's tool and task -- how a model whose precisions route
  // to different tools is told apart.
  precisions?: Record<string, { tool: string | null; task: string | null }>
  // What each routed tool runs with when nothing is set: the task's defaults
  // plus the schema's (genai), the detected input shape (benchmark_app).
  defaults?: Partial<Record<BenchTool, Record<string, BenchParamValue>>>
}

// The plan phase's progress: the print-only job plus the commands it has listed.
// `ready` flips true once the job has finished, at which point `commands` is the
// full set to review (benchmark/service/runner.py plan_manifest).
export interface BenchPlanData {
  job: BenchJob
  ready: boolean
  commands: BenchPlanCommand[]
}

export interface BenchJob {
  id: string
  kind: 'setup' | 'run' | 'plan'
  status: BenchJobStatus
  returncode: number | null
  started_at: number
  finished_at: number | null
  duration: number
  log_path: string
  meta: {
    stage?: BenchStage
    force?: boolean
    models?: { id: string; build?: string }[]
    // Uppercase, as the pipeline spells them. Absent on a build-only job and on
    // runs started before the request could name devices.
    devices?: string[]
    // BENCH_RUN_NAME: what every result directory this job wrote is named after.
    run_name?: string
    // Whether this run held quiet mode from start to finish. False means the
    // user restored full monitoring part-way through, so the results were taken
    // in a dirtied environment and are not comparable with other runs. Absent on
    // build-only jobs (nothing to measure) and on runs from before quiet mode.
    quiet_held?: boolean
  }
  // Present only when the request asked for a log tail (?offset=).
  chunk?: string
  offset?: number
  size?: number
}

// --- Benchmark network settings (GET/POST /bench/network) --------------------
// Each value resolves Settings page > config.yaml > the service's environment.
export type BenchNetSource = 'settings' | 'config' | 'env' | 'none'

export interface BenchNetEffective {
  value: string
  source: BenchNetSource
  // https_proxy only: it is reusing http_proxy.
  follows?: 'http_proxy'
  // Proxies only: Settings forces a direct connection.
  direct?: boolean
}

export interface BenchNetworkData {
  // The Settings layer. Proxy passwords are masked; the token never leaves the server.
  settings: {
    hf_endpoint: string
    http_proxy: string
    https_proxy: string
    no_proxy: string
    direct: boolean
    hf_token_set: boolean
    hf_token_preview: string | null
  }
  effective: {
    hf_endpoint: BenchNetEffective
    http_proxy: BenchNetEffective
    https_proxy: BenchNetEffective
    no_proxy: BenchNetEffective
    hf_token: { set: boolean; source: BenchNetSource; preview: string | null }
  }
  store_file: string
  updated_at: number
  // POST only: automatic work restarted because the settings changed.
  restarted?: Array<'bootstrap' | 'model_list'>
  success?: boolean
}

export interface BenchNetworkUpdate {
  hf_endpoint: string
  http_proxy: string
  https_proxy: string
  no_proxy: string
  direct: boolean
  hf_token: { action: 'keep' } | { action: 'clear' } | { action: 'set'; value: string }
}

export interface BenchNetworkCheck {
  // proxy_tls[_2]: does an https:// proxy address really speak TLS.
  name: 'pypi' | 'hf_endpoint' | 'hf_token' | 'proxy_tls' | `proxy_tls_${number}`
  url?: string
  via?: string
  // null = not checked (an earlier probe it depends on failed).
  ok: boolean | null
  status?: number | null
  kind?: string | null
  detail?: string
  user?: string | null
  elapsed_ms?: number
}

export interface BenchNetworkTestResult {
  ok: boolean
  checks: BenchNetworkCheck[]
}

export interface BenchEnvData {
  enabled: boolean
  env_root: string
  src_root: string
  venv_dir: string
  venv_exists: boolean
  venv_usable: boolean
  // The active (base) venv can import huggingface_hub -- enough to list and
  // download models. OpenVINO is built per-version on demand at benchmark time.
  hf_ready: boolean
  genai_ready: boolean
  // hf_ready: the tab is usable -- browsing and downloading need only the `hf`
  // CLI. A benchmark additionally needs `ov_versions` to contain the version it
  // was asked for; that column is installed by setup, never by the run.
  ready: boolean
  // The venv's package list is still being read on a server-side background
  // thread. Until it clears, `versions` is empty and `venv_usable`/`ready` are
  // false because the answer is unknown -- not because anything is wrong.
  probing: boolean
  versions: Record<string, string | null>
  // Runtimes already installed on disk, and the one the active venv points at.
  // `ov_versions` is what the Models tab tags as installed and what gates its
  // Run button; `active_ov` is diagnostics (a run switches in its own process).
  ov_versions: string[]
  active_ov: string | null
  // Every version the version dropdown offers, newest first: a static list, what
  // PyPI publishes for the openvino/-tokenizers/-genai trio, and the installed.
  ov_choices: string[]
  // Each BUILT OpenVINO version and the exact packages inside its venv. What the
  // Environment drawer's dropdown lists; empty until a version has been built, so
  // the drawer's package list is empty on a fresh environment.
  ov_versions_detail: { version: string; packages: Record<string, string | null> }[]
  models_dir: string
  model_count: number
  setup_script: string
  setup_job: BenchJob | null
  // Whichever job currently holds the single execution slot, if any.
  busy: BenchJob | null
}

/** One OpenVINO conversion of a source model, as cached by search_models.py. */
export interface BenchModelVariant {
  repo: string
  // null when the repo name carries no recognisable weight-format suffix.
  precision: BenchPrecision | null
}

// Weight / KV-cache footprint for a model, as enriched by
// benchmark/service/search_models.py (build_memory) and served through
// GET /bench/models. Every field is optional: a v1 cache or a model whose
// config could not be read carries none, and the UI treats absence as "unknown"
// rather than zero. Sizes are bytes; params is a raw parameter count.
export interface BenchModelMemory {
  params?: number | null
  arch?: {
    hidden_size?: number
    num_hidden_layers?: number
    num_attention_heads?: number
    num_kv_heads?: number
    head_dim?: number
    vocab_size?: number
    max_position_embeddings?: number
  }
  // Extra memory per prompt/generated token, driven by sequence length.
  kv_cache_bytes_per_token?: number
  kv_cache_dtype_bytes?: number
  // The vocab-wide output projection, materialised per position.
  logits_bytes?: number
  // Authoritative on-disk weight size per precision; the *_est variant is the
  // parameter-count estimate used when a real file size is unavailable.
  weights_bytes?: Partial<Record<BenchPrecision, number>>
  weights_bytes_est?: Partial<Record<BenchPrecision, number>>
  // The model's architectural context limit (max_position_embeddings), promoted
  // out of `arch` for direct reading.
  max_window_size?: number
}

// A benchmarkable model. `task`/`downloads`/`likes` describe the OpenVINO
// conversion rather than the original repo — that is what the cache enumerates,
// and reading the source repo's own stats would cost one HF lookup per model.
export interface BenchModel {
  id: string
  task: string | null
  downloads: number
  likes: number
  last_modified: string | null
  variants: BenchModelVariant[]
  // Precisions this model can be downloaded in, derived from `variants`.
  precisions: BenchPrecision[]
  // Per-precision presence in the runtime IR directory. Only lists precisions
  // that are either offered or already present.
  local: Partial<Record<BenchPrecision, boolean>>
  // What each downloaded precision is holding on disk, in bytes. Only the ones
  // actually present: a precision that is offered but not downloaded has no
  // size, and a 0 would read as "already here, costs nothing".
  local_bytes: Partial<Record<BenchPrecision, number>>
  downloaded: boolean
  // Weight/KV-cache footprint; absent on a v1 cache or an unreadable config.
  memory?: BenchModelMemory | null
}

// Cache status without the list, as carried by the `models` SSE event.
export interface BenchModelsState {
  total: number
  // 1 = the original list-of-ids cache, still readable; 2 = objects with variants.
  version: number
  updated_at: string | null
  refreshing: boolean
  last_error: string | null
  cache_file: string
  cached: boolean
}

export interface BenchModelsData extends BenchModelsState {
  models: BenchModel[]
  count: number
  matched: number
}

// The filesystem downloaded weights land on, as read by GET /bench/models/disk.
// The figures are null when the volume could not be read at all, which the
// pre-download check renders as "unknown" rather than as "full".
export interface BenchDiskData {
  /** The models root the sizes are about, for the dialog to name. */
  path: string
  total_bytes: number | null
  used_bytes: number | null
  free_bytes: number | null
}

// --- /bench/events -------------------------------------------------------
// The server pushes these instead of the tab polling for them; see
// benchmark/service/events.py.

/** An incremental slice of a job's log, at absolute byte offsets. */
export interface BenchLogDelta {
  job_id: string
  start: number
  end: number
  chunk: string
  // Snapshot only: the stream joined a job already in progress, so `start` is
  // not the beginning of the log.
  truncated?: boolean
}

export type BenchEvent =
  | {
      type: 'snapshot'
      env: BenchEnvData
      job: BenchJob | null
      log: BenchLogDelta | null
      models: BenchModelsState | null
      results_rev: number
      network?: BenchNetworkData | null
    }
  | { type: 'job'; job: BenchJob }
  | ({ type: 'log' } & BenchLogDelta)
  | { type: 'env'; env: BenchEnvData }
  | { type: 'models'; models: BenchModelsState }
  | { type: 'results'; rev: number }
  | { type: 'network'; network: BenchNetworkData }

export interface BenchRunsData {
  current: BenchJob | null
  recent: BenchJob[]
}

/**
 * Quiet mode: the gate that stands SmarTune's own background activity down for
 * the duration of a measured run, so the load a run competes with does not
 * depend on which dashboard page happens to be open.
 */
export interface BenchQuietModeState {
  /** Is the gate in effect right now? False while the user has it dropped. */
  active: boolean
  /** Does a run hold quiet mode at all? False outside a measured run. */
  held: boolean
  /** The run id holding it, for logs/diagnosis. */
  owner: string | null
  /** Epoch seconds the hold started. */
  since: number | null
  /** Has the user dropped the gate during this hold? Latches until the run ends. */
  user_exited: boolean
}

/** One reason a measured run cannot start. */
export interface BenchPreflightBlocker {
  name: string
  reason?: string
  action?: string
  apps?: { app_id: string | null; app_name: string | null }[]
}

export interface BenchPreflightData {
  blocked: boolean
  blockers: BenchPreflightBlocker[]
  quiet_mode: BenchQuietModeState
}

/**
 * The running run's most recent hardware sample, straight off the sampler that
 * is already writing metrics.csv. Column names are that CSV's schema
 * (benchmark/service/sampler.py COLUMNS) -- CPU/memory/GPU/NPU only, since it
 * collects no disk or network counters.
 */
export interface BenchRunSampleData {
  row: Record<string, number | null> | null
  /** False once the run's sampler has been torn down. */
  sampling: boolean
  period_s: number | null
  quiet_mode: BenchQuietModeState
}

export interface BenchResultRow {
  model: string
  quant: string
  status: string
  task?: string
  device?: string
  port?: string
  model_dir?: string
  log_file?: string
  // KPIs scraped from detail.log plus hardware medians over the case's
  // measurement window. Absent for a case the aggregation step could not parse.
  metrics?: Record<string, number>
  // How the aggregator classified the case: device, precision, mode, batch_size.
  // Its spellings, not summary.tsv's -- see BenchMatrixRow.
  dimensions?: Record<string, string>
  // One line from detail.log saying why a failed case failed. Failures differ:
  // "the NPU compiler rejected this quantisation" and "the device fell off the
  // bus" call for different responses, and "failed" alone says neither.
  failure_reason?: string | null
}

export interface BenchResultRun {
  backend: string
  run: string
  dir: string
  updated_at: number
  report: string | null
  rows: BenchResultRow[]
  // Metric keys present on this run's rows, in the order they were first seen.
  metric_columns: string[]
  ok: number
  failed: number
}

export interface BenchResultsData {
  runs: BenchResultRun[]
  count: number
  // Descriptors for every metric key any run produced. Optional so an older
  // server still renders, just with derived column titles.
  metrics?: BenchMetricMeta[]
  primary_metric?: string | null
  benchmarks_dir: string
  metrics_available: boolean
}

// What a metric key means, so a chart can label an axis and know which end of it
// is good without the frontend keeping its own table of every KPI the pipeline
// might emit.
export interface BenchMetricMeta {
  key: string
  label: string
  unit: string | null
  // Three-valued on purpose. null means the metric has no direction -- a clock
  // frequency or an input length is worth showing and meaningless to rank -- so
  // "best in row" is left unmarked rather than picked arbitrarily.
  higher_is_better: boolean | null
  group: string
  group_label: string
  // What the number actually means, where the name does not say. Mostly the
  // derived ratios, whose denominator decides how they read -- a column of
  // 1.00× means "this row is the baseline" for one metric and "this sweep had
  // nothing to compare with" for another. Shown on hover.
  description?: string | null
}

// One case, flattened out of its run directory. A run holds a single device, so
// every cross-device comparison spans several of them; the backend does that
// join and hands back a plain long table.
export interface BenchMatrixRow {
  backend: string
  // The run directory this case was measured in. Benchmarking the same model,
  // precision and device again produces another row with another run, not a
  // replacement -- every repetition is kept.
  run: string
  // The invocation the run directory belongs to. One job sweeps every device it
  // was asked for, so several runs ("<job>_CPU", "<job>_NPU") share one job --
  // that is what the Results tab folds by.
  job: string
  // When the job started, from the timestamp its name carries. null for a tree
  // whose directories were not named by runner.py (the legacy "TEST" ones);
  // read `updated_at` instead.
  job_started_at: number | null
  // The OpenVINO version this case was measured against, from the run_meta.json
  // the run wrote. null for anything measured before that file existed: the
  // tree holds no other trace of the version, so it is shown as unknown rather
  // than guessed from the versions installed today.
  ov?: string | null
  // When that run last wrote its summary, for ordering repetitions by age.
  updated_at: number
  model: string
  // Lowercase, matching the aggregator: summary.tsv writes "NPU" where the
  // medians CSV writes "npu", and grouping on the raw string would split one
  // device into two.
  device: string
  // "int4" -- the weight format alone, where `quant` is the exported variant
  // ("int4_ov", "int4_cw_ov") that names the repository it came from.
  precision: string
  quant: string
  mode: string
  batch_size: string
  // The parameter-sweep combination this case was, every parameter it ran with,
  // and which of them its sweep varied. Empty for a case from before sweeps.
  variant?: string
  params?: Record<string, string>
  swept?: string[]
  // Multi-round runs: which round this case is (0 = the warm-up, left out of
  // every median), of how many, and whether the hardware sampler ran in full for
  // it. null / true for a single-round run.
  round?: number | null
  rounds?: number | null
  sampled?: boolean
  warmup?: boolean
  status: string
  task: string
  case_dir: string
  log_file: string
  model_dir: string
  metrics: Record<string, number>
  // Failed cases are returned too, with the reason: a chart that dropped them
  // would show CPU and GPU with no hint that NPU was ever attempted.
  failure_reason?: string | null
}

export interface BenchMatrixData {
  rows: BenchMatrixRow[]
  // Distinct values per axis, sorted -- what the selectors offer.
  dimensions: {
    models: string[]
    devices: string[]
    precisions: string[]
    backends: string[]
    runs: string[]
    // Newest first, unlike the others: a job is a moment, and the one a reader
    // wants at the top is the last one they started.
    jobs: string[]
    // Only the OpenVINO versions actually recorded; absent from a service too
    // old to report them, and empty for a tree measured before run_meta.json.
    ovs?: string[]
  }
  metrics: BenchMetricMeta[]
  // The metric the pipeline's report profile calls the headline one, and so the
  // one that decides which repetition of a test was the best. null when no
  // pivot report has been produced yet.
  primary_metric?: string | null
  benchmarks_dir: string
  metrics_available: boolean
}

// The hardware samples taken while one case was being measured -- what the
// medians reported everywhere else were taken over. A median cannot tell a case
// that ramped from 15 W to 40 W from one that sat at 28 W; this can.
export interface BenchTimelineData {
  case_dir: string
  // Epoch seconds bounding the measurement window, as the aggregation step
  // defines it. Shown only as a duration; `t` is what the chart plots.
  start: number
  end: number
  duration_s: number
  count: number
  // Seconds into the window, one per sample.
  t: number[]
  // Keyed by the *median* metric name (`cpu_usage_percent_median`), so the same
  // descriptors that label a table column label this chart's axis. A gap in a
  // series is null -- a collector that missed a tick, never a zero.
  series: Record<string, (number | null)[]>
}

// Bench actions distinguish three outcomes rather than two: the slot being busy
// and "an environment already exists" are both 409s that the UI answers with a
// prompt, not an error toast.
export type BenchActionResult<TOk> =
  | { status: 'ok'; data: TOk }
  | { status: 'conflict'; data: any; message: string }
