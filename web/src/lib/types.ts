export type DeviceLetter = "A" | "B";
export type SourceFunc = "VOLT" | "CURR";
export type SyncMode = "trigger" | "parallel" | "sequential";
export type Quantity = "volts" | "amps" | "ohms" | "watts";
export type WireMode = "2W" | "4W";
export type SweepDirection = "forward" | "reverse" | "double";
export type SweepLeg = "fwd" | "rev";

export interface Metric {
  min: number | null;
  max: number | null;
  mean: number | null;
  std: number | null;
  count: number;
}

export interface Stats {
  n: number;
  volts: Metric;
  amps: Metric;
  ohms: Metric;
  watts: Metric;
}

export interface Reading {
  time: string;
  volts: number;
  amps: number;
  ohms: number | null;
  watts: number | null;
  /**
   * Which quantity the source is holding at its compliance for this sample
   * ("current" when sourcing volts and the current limit is in force,
   * "voltage" when sourcing amps and the voltage limit is in force), or null
   * when the source is not pinned.
   */
  at_limit?: "current" | "voltage" | null;
  /**
   * The input side of the same instant: the function the source was told to
   * hold, the level in force and the compliance limit on the other quantity
   * (see Device.commanded in the backend).  All three are null/absent while
   * the card's output is off -- nothing is applied then.
   */
  src_func?: "VOLT" | "CURR" | null;
  v_set?: number | null;
  i_set?: number | null;
}

export interface Device {
  letter: DeviceLetter;
  connected: boolean;
  /** This card's own sourcing setup (independent of the other card). */
  source?: SourceFunc;
  level?: number;
  compliance?: number;
  auto_range?: boolean;
  address: string;
  transport: string;
  port: number;
  timeout_ms: number;
  idn: string;
  output: boolean;
  four_wire: boolean;
  wire: WireMode;
  last: Reading | null;
  stats: Stats;
  /** Why the last sample cannot be trusted, or null when it can. */
  fault?: string | null;
  /**
   * When this card was last programmed. A sample older than this was taken
   * under the previous setting, so the readout is not an answer to the current
   * source configuration (the backend stamps it on Apply / auto setup).
   */
  programmed_at?: string | null;
  /** Set when this card and another report the same instrument serial. */
  twin?: string | null;
  /** High capacitance mode as the unit reported it (null until asked). */
  hcap?: boolean | null;
  /** The mnemonic this firmware answers for it, once the app has probed. */
  hcap_command?: string | null;
  /** The last `*TST?` / `*CAL?` this card ran, kept for the panel. */
  self_test?: MaintenanceResult | null;
  self_cal?: MaintenanceResult | null;
}

/** The instrument's own checks: a result code, not a boolean. */
export interface MaintenanceResult {
  /** The SCPI command that produced it (`*TST?` or `*CAL?`). */
  command: string;
  /** True when the code was 0 — the only pass. */
  pass: boolean;
  /** What the unit answered; a service call wants the number, not "failed". */
  code: number;
  raw?: string;
  /** How long the instrument took, measured by the host. */
  seconds: number;
  /** Whether the card's own setup was put back afterwards. */
  reapplied?: boolean;
}

/** A card's AC drive: a sine added to its DC level, stepped once per sample. */
export interface AcSetting {
  enabled: boolean;
  /** Peak amplitude, in the card's source units (V or A). */
  amplitude: number;
  frequency: number;
}

export interface Settings {
  source: SourceFunc;
  level: number;
  compliance: number;
  auto_range: boolean;
  four_wire: boolean;
  wire: WireMode;
  sync_mode: SyncMode;
  /** Cards this session sources/measures with; unselected units are left alone. */
  targets: DeviceLetter[];
  /** Per-card AC drive (absent on an older backend). */
  ac?: Record<DeviceLetter, AcSetting>;
}

export type JobState = "idle" | "running" | "done" | "error";

export interface Job {
  id?: string;
  kind?: string;
  state: JobState;
  progress: number;
  total: number;
  started?: string;
  message?: string;
  x?: number;
}

export interface StreamState {
  running: boolean;
  interval_ms: number;
  /** "timer" = instrument-timed bursts (fast), "host" = one poll per tick */
  mode?: "timer" | "host";
  /** measured spacing of the last burst, in ms */
  achieved_ms?: number | null;
  /** measurement aperture the fast path programmed, in ms */
  aperture_ms?: number | null;
  /** Cards a running job owns: the live readout skips them until it ends. */
  busy?: DeviceLetter[];
  /** Samples this run could not take (error or timeout), never silent. */
  missed?: number;
}

export interface SessionFile {
  name: string;
  size: number;
}

export interface Session {
  id: string;
  name: string;
  dir: string;
  created: string;
  counts: {
    measurements: number;
    sweep_points: number;
    pulse_points: number;
    gate_points: number;
  };
  files: SessionFile[];
}

export interface AutoSetup {
  at: string;
  ohms: number | null;
  source: SourceFunc;
  level: number;
  compliance: number;
  note: string;
  trace: { amps: number; volts: number; measured_amps: number }[];
  output_on: boolean;
}

export interface ServerInfo {
  /** Epoch seconds, as the backend reported them (`time.time()`). */
  started: number;
  uptime_s?: number;
  data_dir: string;
  pid?: number;
  version?: string;
  python?: string;
  /** What uvicorn was told, or null when the app was booted in-process. */
  host?: string | null;
  port?: number | null;
  /** The line a restart runs, so the panel can say what comes back. */
  command?: string[];
  /** True in the packaged desktop build, where a restart re-runs the binary. */
  frozen?: boolean;
  session?: string | null;
}

export interface AppState {
  devices: Record<DeviceLetter, Device>;
  settings: Settings;
  stream: StreamState;
  job: Job;
  session: Session | null;
  server: ServerInfo;
  last_sweep?: LastSweep | null;
  last_pulse?: LastPulse | null;
  /** Both filter blocks: what the instruments do and what the app does. */
  filters?: FiltersState;
  /** Result of the last automatic setup, when one has been run. */
  auto?: AutoSetup | null;
}

export type FilterMode = "none" | "moving" | "median" | "ema";

/** The instrument's own noise controls (B2900B: aperture, zero cancel, output LP). */
export interface HardwareFilters {
  /** Integration time in seconds; 0 (or null) lets the instrument choose. */
  aperture_s: number;
  /** Zero cancel (the B2900's null): subtracts a captured offset. */
  zero_cancel: boolean;
  /** Analogue low-pass on the source output, not on the reading. */
  output_filter: boolean;
  output_filter_hz: number;
  /** Mains frequency the rejection is built for (50 or 60 Hz). */
  mains_hz: number;
  /** Whole mains cycles inside the integration window; 0 = off.  k cycles at
   *  f Hz *is* an aperture of k/f, and it nulls that frequency and its
   *  harmonics because the pickup integrates to zero over one period. */
  mains_cycles: number;
}

/** The app's digital filter, applied to every sample it publishes. */
export interface SoftwareFilters {
  mode: FilterMode;
  window: number;
}

export interface FiltersState {
  hardware: HardwareFilters;
  software: SoftwareFilters;
  /** What the mains setting resolves to -- the window really in force. */
  mains?: { hz: number; cycles: number; aperture_s: number; on: boolean };
  /** What each card's digital filter is actually doing right now. */
  applied: Record<DeviceLetter, { mode: FilterMode; window: number; active: boolean }>;
}

export interface LogEntry {
  time: string;
  device: string | null;
  text: string;
  level: "tx" | "rx" | "info" | "err";
}

export interface SeriesRow {
  device: DeviceLetter;
  index: number;
  /** "fwd" on the up-ramp, "rev" on the way back down (double sweeps) */
  leg?: SweepLeg;
  x: number;
  volts: number;
  amps: number;
  ohms: number | null;
  watts: number | null;
}

export interface SweepParams {
  start: number;
  stop: number;
  points: number;
  delay_ms: number;
  compliance: number;
  direction?: SweepDirection;
}

export interface LastSweep {
  run_id: string;
  source: SourceFunc;
  params: SweepParams;
  series: Record<DeviceLetter, SeriesRow[]>;
  aborted: boolean;
}

export interface LastPulse {
  run_id: string;
  source: SourceFunc;
  params: {
    peak: number;
    base: number;
    width_ms: number;
    period_ms: number;
    count: number;
    delay_ms?: number;
    aperture_ms?: number;
    read_mode?: string;
    window_ms?: number;
    interval_ms?: number;
  };
  series: Record<DeviceLetter, { values: number[]; stats: PulseSummary; rows: PulseRow[] }>;
  skew_ms: number;
  aborted: boolean;
}

export interface SweepState {
  runId: string | null;
  source: SourceFunc;
  running: boolean;
  aborted: boolean;
  rows: Record<DeviceLetter, SeriesRow[]>;
  params: SweepParams | null;
}

export interface PulseRow {
  index: number;
  measured: number;
  volts: number;
  amps: number;
  ohms: number | null;
  /** Time of this reading, in ms from the pulse's trigger (it repeats every pulse). */
  t_ms?: number;
  /** Pulse number this reading belongs to (waveform runs read many per pulse). */
  pulse?: number;
  /** Position of the reading inside its pulse (waveform runs only). */
  sample?: number;
  /** Source level in force when the reading was taken. */
  level?: number;
  /**
   * When this pulse fired, in ms from the run's first arm. A paced train
   * (waveform read, alternating polarity) is not fired on the programmed
   * period, so this is the honest x axis for a train plot.
   */
  at_ms?: number;
}

/** One measuring window of a pulse waveform read: pre-edge, in-pulse or tail. */
export interface PulseWindow {
  n: number;
  mean: number | null;
  min: number | null;
  max: number | null;
  /** The measuring time this window covered, in ms. */
  ms: number;
}

export interface PulseWindows {
  pre: PulseWindow;
  pulse: PulseWindow;
  post: PulseWindow;
}

export interface PulseSummary {
  n: number;
  mean: number | null;
  min: number | null;
  max: number | null;
  std: number | null;
}

/**
 * The square-wave AC result: the two phases of the wave, averaged.
 *
 * Sent only by an `ac` read, where the run samples the centre of the high phase
 * and of the low phase once per cycle.  `v_ac` / `i_ac` are amplitudes (the
 * half-difference of the phases) and `r_ac` is their ratio -- what the DUT
 * presents at the excitation frequency.
 */
export interface PulseAc {
  frequency: number;
  cycles: number;
  v_peak: number | null;
  v_trough: number | null;
  i_peak: number | null;
  i_trough: number | null;
  v_ac: number | null;
  i_ac: number | null;
  r_ac: number | null;
}

export interface GateRow {
  index: number;
  /**
   * Horizontal axis: the driver level for a gated run, the elapsed time in
   * seconds when the channel is read continuously.
   */
  x?: number;
  measured: number;
  volts: number;
  amps: number;
  ohms: number | null;
  /** Elapsed seconds since the run started (continuous readback only). */
  t?: number;
  /** Gate level in force at that instant (continuous readback only). */
  drive?: number;
}

/** 3-gate measurement: one SMU drives the gate, the other sources and measures the channel. */
export interface GateState {
  runId: string | null;
  /** Card that drives (pulses or holds a constant level). */
  gate: DeviceLetter | null;
  /** Source-measure card: biases the channel and reads it. */
  channel: DeviceLetter | null;
  mode: "pulse" | "dc" | "sweep";
  /** Source function of the measuring card; decides what "measured" means. */
  measure: SourceFunc;
  /** Bias function of the measuring card (VOLT reads current, CURR reads volts). */
  chanSource: SourceFunc;
  /** "gated" = one point per pulse/step, "continuous" = free-running readback. */
  readMode: "gated" | "continuous";
  /** The measuring card's square-wave AC blocks, when it ran as one. */
  ac?: GateAc | null;
  /** What a sweep steps: the channel (output curve) or the gate (transfer). */
  sweepTarget?: "gate" | "channel";
  running: boolean;
  aborted: boolean;
  rows: GateRow[];
  stats: PulseSummary | null;
  skew_ms: number | null;
  /** Spacing the continuous readback actually achieved, in ms. */
  achieved_ms?: number | null;
  /** Requested look-ahead window in ms (0 = as long as the drive). */
  span_ms?: number | null;
  /**
   * Integration time the run actually measured with, in ms.  Null means the
   * instrument picked one (auto).  A pulse drive uses the tab's own Aperture
   * field; everything else uses the Filtering card's integration time.
   */
  aperture_ms?: number | null;
  /** Pre / pulse / post windows around each pulse edge, on a trace read. */
  windows?: PulseWindows | null;
  /** The programmed gate waveform: one point per edge, x = seconds. */
  drive: { x: number; y: number }[];
  warning: string | null;
  params: Record<string, number | string> | null;
}

/**
 * The measuring card's square-wave AC result inside a 3-gate run.
 *
 * One block for a constant gate drive (the whole run is `cycles` cycles), or one
 * block per gate step for a gate sweep, which is what gives R at the excitation
 * frequency against gate bias.
 */
export interface GateAc {
  frequency: number;
  cycles: number;
  gate?: number | null;
  v_peak: number | null;
  v_trough: number | null;
  i_peak: number | null;
  i_trough: number | null;
  v_ac: number | null;
  i_ac: number | null;
  r_ac: number | null;
  blocks?: GateAc[];
}

export interface PulseState {
  runId: string | null;
  source: SourceFunc;
  running: boolean;
  aborted: boolean;
  rows: Record<DeviceLetter, PulseRow[]>;
  stats: Record<DeviceLetter, PulseSummary | null>;
  /** The square-wave AC result, when the run was an `ac` read. */
  ac?: Record<DeviceLetter, PulseAc | null>;
  /** Pre / pulse / post measuring windows, on a waveform read. */
  windows?: Record<DeviceLetter, PulseWindows | null>;
  skew_ms: number | null;
  params: {
    peak: number;
    base: number;
    width_ms: number;
    period_ms: number;
    count: number;
    delay_ms: number;
    /** Biphasic train: +peak, -peak, +peak ... (armed one pulse at a time). */
    alternate?: boolean;
    /** "per_pulse" = one integration per pulse, "waveform" = a burst inside each. */
    read_mode?: PulseRunMode;
    /** Capture window and its sample spacing, in ms (waveform runs). */
    window_ms?: number;
    interval_ms?: number;
    /** Named measuring windows: before the rising edge, after the falling one. */
    pre_ms?: number;
    post_ms?: number;
  } | null;
}

export type PulseRunMode = "per_pulse" | "waveform" | "ac";

export interface ConnectionConfig {
  address: string;
  transport: string;
  port: number;
  timeout_ms: number;
}
