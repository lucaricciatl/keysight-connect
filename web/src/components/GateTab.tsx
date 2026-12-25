import { useEffect, useMemo, useRef, useState } from "react";
import AcFields from "./AcFields";
import NumberField from "./NumberField";
import Plot from "./Plot";
import PulsePreview from "./PulsePreview";
import SavePlotButtons from "./SavePlotButtons";
import FilterPanel, { filterLabel } from "./FilterPanel";
import { Panel, Segmented, Toggle } from "./ui";
import { downloadCsv, timestampSlug } from "../lib/csv";
import { downloadPlotsPng, type PlotExportSpec } from "../lib/plotPng";
import { axisTick, CURRENT_UNITS, measureUnit, si, VOLTAGE_UNITS } from "../lib/format";
import { useStored } from "../lib/persist";
import type { AppApi } from "../hooks/useApp";
import type { AcSetting, DeviceLetter, SourceFunc, WireMode } from "../lib/types";

const MS = [
  { label: "ms", scale: 1 },
  { label: "µs", scale: 1e-3 },
];

/** 0.1 -> "0.1", 10 -> "10", 0.2 -> "0.2": an integration time without a trail
 *  of floating-point zeros. */
const formatMs = (ms: number) => Number(ms.toPrecision(3)).toString();

/**
 * Three-terminal measurement: one SMU drives the gate (pulse train, a constant
 * level, or a stepped sweep) while the other — the source-measure card —
 * biases the channel and reads it.
 *
 * The channel can be readback two ways.  Gated: one point per pulse or per
 * gate step, integrated inside the drive.  Continuous: the source-measure unit
 * free-runs at its own interval for as long as the drive lasts, so the plot is
 * the channel response in time (pulses show up as periodic bumps) instead of
 * one number per pulse.
 */
export default function GateTab({ app }: { app: AppApi }) {
  const { state, gate, actions, busy } = app;
  // Which card does the sourcing *and* measuring.  Its partner drives the gate.
  const [chan, setChan] = useStored<DeviceLetter>("gate.chan", "B");
  const [mode, setMode] = useStored<"pulse" | "dc" | "sweep">("gate.mode", "pulse");
  const [readMode, setReadMode] = useStored<"gated" | "continuous">(
    "gate.read_mode",
    "gated",
  );
  const [readInterval, setReadInterval] = useStored<number>("gate.read_interval_ms", 20);
  // Named measuring windows around each gate pulse edge.  A trace carries them;
  // a gated read is one integrated point per pulse, so asking for them switches
  // the readback to Continuous rather than silently returning nothing.
  const [preMs, setPreMs] = useStored<number>("gate.pre_ms", 0);
  const [postMs, setPostMs] = useStored<number>("gate.post_ms", 0);
  // How long to keep looking, in ms.  0 = as long as the gate drive runs.
  const [span, setSpan] = useStored<number>("gate.span_ms", 0);
  const [logR, setLogR] = useState(false);
  // Read the run as a curve against the driven level (default, the way the
  // I-V sweep tab reads) or as a time trace.
  const [xAxis, setXAxis] = useStored<"time" | "drive">("gate.x_axis", "drive");
  // What "Sweep" steps.  "channel" is the output curve: the source-measure card
  // ramps its own level while the gate holds a bias -- the same measurement as
  // the I-V sweep tab, with a gate bias on the DUT.  "gate" is the transfer
  // curve: the driver ramps the gate and the channel stays at its bias.
  const [sweepTarget, setSweepTarget] = useStored<"gate" | "channel">(
    "gate.sweep_target",
    "channel",
  );
  // The channel half of a channel sweep keeps its own numbers, so switching
  // back to a gate sweep does not inherit a range meant for another card.
  const [chanStart, setChanStart] = useStored<number>("gate.chan_sweep_start", 0);
  const [chanStop, setChanStop] = useStored<number>("gate.chan_sweep_stop", 1);
  const [chanPoints, setChanPoints] = useStored<number>("gate.chan_sweep_points", 41);
  const [chanDwell, setChanDwell] = useStored<number>("gate.chan_sweep_dwell_ms", 20);

  // driver
  const [source, setSource] = useStored<SourceFunc>("gate.source", "VOLT");
  const [base, setBase] = useStored<number>("gate.base", 0);
  const [peak, setPeak] = useStored<number>("gate.peak", 2);
  const [width, setWidth] = useStored<number>("gate.width_ms", 1);
  const [period, setPeriod] = useStored<number>("gate.period_ms", 10);
  const [delay, setDelay] = useStored<number>("gate.delay_ms", 0.5);
  const [aperture, setAperture] = useStored<number>("gate.aperture_ms", 0.1);
  const [compliance, setCompliance] = useStored<number>("gate.compliance", 1e-3);

  // measuring side
  const [chanSource, setChanSource] = useStored<SourceFunc>("gate.chan_source", "VOLT");
  const [chanLevel, setChanLevel] = useStored<number>("gate.chan_level", 1);
  const [chanCompliance, setChanCompliance] = useStored<number>("gate.chan_compliance", 1e-3);
  const [wire, setWire] = useStored<WireMode>("gate.wire", "2W");

  // AC drive on the measuring card.  Sent with the run (like every other field
  // here), and only possible while the gate drive is constant and the channel is
  // read one point at a time.  The gate driver never gets one: the run programs
  // that card's level itself (constant, stepped, or a pulse train), so a sine on
  // top of it is not what a 3-gate run measures -- the API refuses it.
  const [chanAc, setChanAc] = useState<AcSetting>({
    enabled: false,
    amplitude: 0,
    frequency: 1,
  });
  // The shape of that AC drive.  "sine" is stepped once per read, so it needs a
  // constant gate; "pulse" is the card's own square wave, clocked by the
  // instrument, so it also rides a gate sweep -- one block of cycles per step.
  const [chanAcMode, setChanAcMode] = useStored<"sine" | "pulse">(
    "gate.chan_ac_mode",
    "sine",
  );
  const [chanAcCycles, setChanAcCycles] = useStored<number>("gate.chan_ac_cycles", 20);

  const [sweepStart, setSweepStart] = useStored<number>("gate.sweep_start", 0);
  const [sweepStop, setSweepStop] = useStored<number>("gate.sweep_stop", 2);
  const [sweepPoints, setSweepPoints] = useStored<number>("gate.sweep_points", 21);
  const [dwell, setDwell] = useStored<number>("gate.dwell_ms", 50);

  const [count, setCount] = useStored<number>("gate.count", 100);
  const [interval, setIntervalMs] = useStored<number>("gate.interval_ms", 100);
  const [outputOff, setOutputOff] = useStored<boolean>("gate.output_off", true);

  // The selector picks the source-measure card; the other one drives.
  const driver = chan === "A" ? "B" : "A";
  if (!state) return null;

  const driverDev = state.devices[driver];
  const channelDev = state.devices[chan];
  const bothConnected = driverDev.connected && channelDev.connected;
  const running = gate.running && state.job.state === "running";
  const activeChanSource = gate.runId ? gate.chanSource : chanSource;
  const measuredUnit = measureUnit(activeChanSource);
  const activeChannel = gate.runId ? gate.channel ?? chan : chan;
  // A channel sweep reads one point per step by construction: the card cannot
  // both walk its own level and free-run, so the read mode is gated there.
  const chanSweep = mode === "sweep" && sweepTarget === "channel";
  const continuous = readMode === "continuous" && !chanSweep;

  const benchAc = state.settings.ac?.[chan];
  const acDraftSignature = useRef<string | null>(null);
  useEffect(() => {
    if (!benchAc) return;
    const signature = JSON.stringify([chan, benchAc]);
    if (signature === acDraftSignature.current) return;
    acDraftSignature.current = signature;
    setChanAc({ ...benchAc });
  }, [chan, benchAc]);

  const squareAc = chanAcMode === "pulse";
  const gateSwept = mode === "sweep" && sweepTarget === "gate" && readMode === "gated";
  // A sine needs the level stepped one point at a time; a square wave is clocked
  // by the instrument, so it also rides a swept gate and a gate pulse train --
  // the last one only while many of its cycles fit inside each gate phase, since
  // a cycle that straddles an edge integrates across two gate levels.
  const gatePhaseMs = Math.min(width, period - width);
  const acPerPhase =
    gatePhaseMs > 0 ? (chanAc.frequency * gatePhaseMs) / 1000 : 0;
  const squareOnPulse = mode === "pulse" && !continuous && acPerPhase >= 5;
  // Continuous + the wave is the trace of the wave: the card's own train is the
  // acquisition and the app reads it out at the read interval, so the only
  // requirement is that the interval resolves the cycle.
  const acPerCycle =
    chanAc.frequency > 0 && readInterval > 0
      ? 1000 / (chanAc.frequency * readInterval)
      : 0;
  const squareOnTrace = continuous && acPerCycle >= 4;
  const acUsable = squareAc
    ? gateSwept ||
      (mode === "dc" && readMode === "gated") ||
      squareOnPulse ||
      squareOnTrace
    : mode === "dc" && readMode === "gated";
  // The measuring card is asking for an AC drive the setup cannot give it -- the
  // run would be refused, so say it here rather than after Run.
  const acBlocked = !acUsable && chanAc.enabled;
  // Why the AC toggle is dead, in the words of the wave that is selected.  One
  // sentence per case: a message that describes the sine while the square wave
  // is selected reads as a bug, and a generic "needs a drive it can ride" says
  // nothing the operator can act on.
  const acReason = acUsable
    ? null
    : !squareAc
      ? "a sine is written onto the source once per sample, so the drive has to step it one point at a time — Constant + Per drive. For a swept or pulsed gate switch Wave to Pulse, which the card's own generator clocks."
      : continuous
        ? `a ${readInterval} ms read interval puts only ${acPerCycle.toFixed(2)} points in a ${(1000 / Math.max(chanAc.frequency, 1e-9)).toFixed(3)} ms cycle, so the trace would alias. Use at most ${(1000 / (4 * Math.max(chanAc.frequency, 1e-9))).toFixed(4)} ms, or lower the frequency to ${(250 / Math.max(readInterval, 1e-9)).toFixed(3)} Hz or less (four points per cycle is the minimum).`
        : mode === "pulse"
        ? `a gate pulse train can carry it, but not at ${chanAc.frequency} Hz: the gate leaves ${gatePhaseMs.toFixed(3)} ms per phase and the wave is one cycle every ${(1000 / Math.max(chanAc.frequency, 1e-9)).toFixed(3)} ms, so only ${acPerPhase.toFixed(2)} cycles fit inside a phase and the rest straddle the edges. Raise the frequency to at least ${(5000 / Math.max(gatePhaseMs, 1e-9)).toFixed(0)} Hz, or lengthen the gate period.`
        : chanSweep
          ? "a channel sweep cannot carry the square wave: the channel's own level is the swept variable, so there is no constant level for it to ride. Sweep the gate instead."
          : "a free-running readback cannot carry the square wave: both want the channel card's trigger model. Read per drive instead.";
  // The integration time the Filtering card is holding, in ms.  A constant or
  // swept gate run measures with it; a pulse drive has its own (the Aperture
  // field), because its window has to fit inside the pulse.
  const benchApertureMs = (state.filters?.hardware.aperture_s ?? 0) * 1000;
  // A pre or post window is three windows per cycle, which only a trace can
  // hold; the gated read is one integrated point per pulse.  Rather than refuse
  // the run for a control the operator just filled in, the readback follows.
  const wantsWindows = mode === "pulse" && (preMs > 0 || postMs > 0);
  const windowsNeedTrace = wantsWindows && !continuous && !chanSweep;
  useEffect(() => {
    if (windowsNeedTrace) setReadMode("continuous");
  }, [windowsNeedTrace, setReadMode]);

  const timingError =
    mode === "pulse" && continuous && span > 0 && span < period
      ? `The span (${span} ms) is shorter than one gate period (${period} ms): the run would come out as a single pulse whatever the pulse count says. Clear the span to run the train you configured, or make it at least one period.`
      : mode === "pulse" && aperture > width
        ? "Aperture cannot be wider than the pulse"
        : mode === "pulse" && delay + width >= period
          ? "Delay + width must fit inside the period"
          : null;

  // Which way to read the run.  Time is the default in every mode: a per-drive
  // pulse run plotted against the gate level stacks every point on one vertical
  // line, because the drive is the same for all of them.  Only a gate sweep
  // has a varying drive, so only there is the transfer curve offered.
  const plottedMode = gate.runId ? gate.mode : mode;
  // What the run on screen swept.  A finished run wins over the form, so
  // flipping the selector does not relabel a curve that is already drawn.
  const plottedTarget: "gate" | "channel" = gate.runId
    ? gate.sweepTarget === "channel"
      ? "channel"
      : "gate"
    : sweepTarget;
  const chanSweepRun = plottedMode === "sweep" && plottedTarget === "channel";
  const canPlotDrive = plottedMode === "sweep";
  const timeAxis = !canPlotDrive || xAxis === "time";

  const xOf = (row: { t?: number; drive?: number; x?: number; index: number }) => {
    if (timeAxis) return typeof row.t === "number" ? row.t : row.index;
    // A channel sweep's horizontal axis is the level the measuring card applied
    // (row.x), not the gate bias it held (row.drive).
    if (chanSweepRun) return typeof row.x === "number" ? row.x : row.index;
    if (typeof row.drive === "number") return row.drive;
    return typeof row.x === "number" ? row.x : row.index;
  };

  // A square-wave AC run measures two phases per cycle, so joining consecutive
  // points with a line draws a sawtooth that is not a time trace.  Markers only,
  // exactly as the Pulses tab draws a waveform read.
  const acBlocks = Boolean(gate.ac);
  const series = useMemo(
    () => [
      {
        name: `Channel ${activeChannel}`,
        color: activeChannel === "A" ? "var(--dev-a)" : "var(--dev-b)",
        points: gate.rows.map((row) => ({ x: xOf(row), y: row.measured })),
        ...(acBlocks ? { line: false } : {}),
      },
    ],
    [gate.rows, activeChannel, timeAxis, acBlocks],
  );

  // The gate waveform, drawn over the same time axis so a bump in the channel
  // response can be matched to the pulse that caused it.  A stepped drive is
  // drawn from the points themselves -- each one knows when its level was
  // applied -- because a dwell plus a readback never lands exactly on the
  // nominal schedule.  Pulses keep the programmed waveform: the instrument
  // clocks those, so the nominal period is the truth.
  const drivePoints = useMemo(() => {
    const rows = gate.rows.filter(
      (row) => typeof row.t === "number" && typeof row.drive === "number",
    );
    if (gate.mode !== "sweep" || rows.length < 2) return gate.drive;
    const points: { x: number; y: number }[] = [];
    rows.forEach((row, index) => {
      if (index > 0) points.push({ x: row.t as number, y: rows[index - 1].drive as number });
      points.push({ x: row.t as number, y: row.drive as number });
    });
    const last = rows[rows.length - 1];
    points.push({ x: last.t as number, y: last.drive as number });
    return points;
  }, [gate.drive, gate.rows, gate.mode]);

  const driveSeries = useMemo(
    () => [
      {
        name: `Gate drive on ${gate.gate ?? driver}`,
        color: "var(--violet)",
        points: drivePoints,
      },
    ],
    [drivePoints, gate.gate, driver],
  );

  const resistanceSeries = useMemo(
    () => [
      {
        name: `R on ${activeChannel}`,
        color: "var(--accent)",
        points: gate.rows
          .filter((row) => typeof row.ohms === "number" && (!logR || (row.ohms ?? 0) > 0))
          .map((row) => ({ x: xOf(row), y: row.ohms as number })),
        ...(acBlocks ? { line: false } : {}),
      },
    ],
    [gate.rows, activeChannel, logR, timeAxis, acBlocks],
  );

  const hasResistance = resistanceSeries[0].points.length > 0;

  // One x range for all stacked plots, anchored at the run start so the pulses
  // line up with the response instead of each chart rescaling itself.
  const timeRange = useMemo<[number, number] | undefined>(() => {
    if (!timeAxis) return undefined;
    let hi = -Infinity;
    for (const row of gate.rows) {
      if (typeof row.t === "number") hi = Math.max(hi, row.t);
    }
    for (const point of drivePoints) hi = Math.max(hi, point.x);
    if (!Number.isFinite(hi) || hi <= 0) return undefined;
    return [0, hi];
  }, [gate.rows, drivePoints, timeAxis]);

  const xLabel = timeAxis
    ? "Time (s)"
    : chanSweepRun
      ? `Channel ${activeChanSource === "VOLT" ? "voltage" : "current"}`
      : `Gate ${source === "VOLT" ? "voltage" : "current"}`;
  const xFormat = (value: number) =>
    timeAxis
      ? `${value.toFixed(value < 1 ? 3 : 2)} s`
      : axisTick(
          value,
          chanSweepRun
            ? activeChanSource === "VOLT"
              ? "V"
              : "A"
            : source === "VOLT"
              ? "V"
              : "A",
        );

  // What the span field resolves to for this drive, so it is not a mystery
  // number: more pulses, more reads, or a longer dwell per gate step.
  const spanInfo = useMemo(() => {
    if (span <= 0) return "as long as the drive";
    if (mode === "pulse") {
      const pulses = Math.max(1, Math.round(span / Math.max(period, 1e-9)));
      return `≈ ${pulses} pulses at ${period} ms`;
    }
    if (mode === "sweep") {
      const steps = Math.max(1, sweepPoints);
      return `≈ ${(span / steps).toFixed(1)} ms dwell over ${steps} steps`;
    }
    const reads = Math.floor(span / Math.max(readInterval, 1e-9));
    return `≈ ${reads} reads at ${readInterval} ms`;
  }, [span, mode, period, sweepPoints, readInterval]);

  // R from the measured V/I pair of each point, never from the setpoint: a
  // driven channel in compliance never sees the programmed level.
  const resistance = useMemo(() => {
    const list = gate.rows.map((r) => r.ohms).filter((o): o is number => typeof o === "number" && isFinite(o));
    if (!list.length) return null;
    const sorted = [...list].sort((a, b) => a - b);
    return sorted[Math.floor(sorted.length / 2)];
  }, [gate.rows]);

  const run = () =>
    actions.runGate({
      gate: driver,
      chan,
      mode,
      sweep_target: sweepTarget,
      read_mode: chanSweep ? "gated" : readMode,
      read_interval_ms: readInterval,
      // Only a pulse train has edges to cut windows at; sending them with a
      // constant or swept drive would be refused, so they are not sent.
      ...(mode === "pulse" ? { pre_ms: preMs, post_ms: postMs } : {}),
      span_ms: span,
      source,
      base,
      peak,
      width_ms: width,
      period_ms: period,
      delay_ms: delay,
      aperture_ms: aperture,
      compliance,
      chan_source: chanSource,
      chan_level: chanLevel,
      chan_compliance: chanCompliance,
      chan_ac: chanAc.enabled,
      chan_ac_amplitude: chanAc.amplitude,
      chan_ac_frequency: chanAc.frequency,
      chan_ac_mode: chanAcMode,
      chan_ac_cycles: chanAcCycles,
      count,
      start: chanSweep ? chanStart : sweepStart,
      stop: chanSweep ? chanStop : sweepStop,
      points: chanSweep ? chanPoints : sweepPoints,
      dwell_ms: chanSweep ? chanDwell : dwell,
      interval_ms: interval,
      output_off: outputOff,
      wire,
    });

  const exportRun = () => {
    if (!gate.runId) return;
    const rows: (string | number | null)[][] = [
      ["index", "x", "t_s", "gate_level", "volts", "amps", "ohms", "measured"],
      ...gate.rows.map((r) => [
        r.index,
        r.x ?? "",
        r.t ?? "",
        r.drive ?? "",
        r.volts,
        r.amps,
        r.ohms,
        r.measured,
      ]),
    ];
    downloadCsv(`gate-${gate.runId}-${timestampSlug()}.csv`, rows);
  };

  // A gate run is one measurement drawn as two or three stacked charts. They
  // share a time axis, so they leave as one picture: the drive that caused the
  // response, the response, and R from the same V/I pair.
  const exportPng = () => {
    const plots: PlotExportSpec[] = [];
    if (drivePoints.length > 1 && timeAxis) {
      plots.push({
        caption: `gate drive on ${gate.gate ?? driver}`,
        series: driveSeries,
        xLabel,
        yLabel: "Gate drive",
        xRange: timeRange,
        xFormat,
        yFormat: (value) => axisTick(value, source === "VOLT" ? "V" : "A"),
        height: 150,
        empty: "no drive programmed",
      });
    }
    plots.push({
      caption: chanSweepRun
        ? `channel ${activeChannel} · swept ${gate.params?.start ?? ""} → ${gate.params?.stop ?? ""}`
        : `channel ${activeChannel} · measured ${activeChanSource === "VOLT" ? "current" : "voltage"}`,
      series,
      xLabel,
      yLabel: `Channel ${activeChanSource === "VOLT" ? "current" : "voltage"}`,
      xRange: timeRange,
      xFormat,
      yFormat: (value) => axisTick(value, measuredUnit),
      height: 300,
      empty: "no points in this run",
    });
    if (hasResistance) {
      plots.push({
        caption: "resistance from the measured V/I pair",
        series: resistanceSeries,
        xLabel,
        yLabel: "R (Ω)",
        logY: logR,
        xRange: timeRange,
        xFormat,
        yFormat: (value) => axisTick(value, "Ω"),
        height: 200,
        empty: "no resistance in this run",
      });
    }
    downloadPlotsPng(`gate-${gate.runId ?? "run"}-${timestampSlug()}`, {
      title: chanSweepRun ? "Channel output at a gate bias" : "3-gate measurement",
      subtitle: chanSweepRun
        ? `${activeChannel} swept ${gate.params?.start ?? ""} → ${
            gate.params?.stop ?? ""
          } ${activeChanSource === "VOLT" ? "V" : "A"} · ${
            gate.gate ?? driver
          } held the gate at ${gate.params?.base ?? ""} · ${gate.rows.length} points`
        : `${activeChannel} sources and measures the channel · ${
            gate.gate ?? driver
          } drives the gate · ${gate.rows.length} points`,
      note: `run ${gate.runId ?? "—"} · ${plottedMode}${
        chanSweepRun ? " (channel)" : ""
      }${continuous ? " · continuous readback" : ""}${
        filterLabel(state.filters) ? ` · filtered (${filterLabel(state.filters)})` : ""
      } · keysight-connect`,
      plots,
    });
  };

  const plotted = gate.rows.some(
    (row) => typeof row.measured === "number" && Number.isFinite(row.measured),
  );

  const driveLabel =
    mode === "sweep"
      ? `sweep ${sweepStart} → ${sweepStop} on ${driver}`
      : mode === "dc"
        ? `constant on ${driver}`
        : `pulse train on ${driver}`;

  return (
    <div className="tab-body gate-tab">
      <Panel
        title="3-gate measurement"
        subtitle={`${chan} sources and measures the channel · ${driver} drives the gate`}
        className="setup-card"
        actions={
          <div className="row-actions">
            {running ? (
              <button type="button" className="btn danger" onClick={() => actions.stopJob()}>
                Stop
              </button>
            ) : null}
            <button
              type="button"
              className="btn primary"
              disabled={!bothConnected || running || Boolean(timingError) || busy === "gate"}
              onClick={run}
            >
              Run
            </button>
          </div>
        }
      >
        <div className="segmented-group">
          <span className="segmented-label">Source measure</span>
          <Segmented
            value={chan}
            onChange={(value) => setChan(value as DeviceLetter)}
            options={[
              { value: "A", label: "A measures" },
              { value: "B", label: "B measures" },
            ]}
          />
        </div>

        <div className="segmented-group">
          <span className="segmented-label">Gate drive</span>
          <Segmented
            value={mode}
            onChange={(value) => setMode(value as "pulse" | "dc" | "sweep")}
            options={[
              { value: "pulse", label: "Pulse" },
              { value: "dc", label: "Constant" },
              { value: "sweep", label: "Sweep" },
            ]}
          />
        </div>

        {mode === "sweep" ? (
          <div className="segmented-group">
            <span className="segmented-label">Sweep</span>
            <Segmented
              value={sweepTarget}
              onChange={(value) => setSweepTarget(value as "gate" | "channel")}
              options={[
                { value: "channel", label: "Channel · output" },
                { value: "gate", label: "Gate · transfer" },
              ]}
            />
          </div>
        ) : null}

        {mode !== "sweep" || sweepTarget !== "channel" ? (
          <div className="segmented-group">
            <span className="segmented-label">Channel read</span>
            <Segmented
              value={readMode}
              onChange={(value) => setReadMode(value as "gated" | "continuous")}
              options={[
                { value: "gated", label: "Per drive" },
                { value: "continuous", label: "Continuous" },
              ]}
            />
          </div>
        ) : null}

        <div className="segmented">
          <button
            type="button"
            className={source === "VOLT" ? "active" : ""}
            onClick={() => setSource("VOLT")}
          >
            Drive V
          </button>
          <button
            type="button"
            className={source === "CURR" ? "active" : ""}
            onClick={() => setSource("CURR")}
          >
            Drive I
          </button>
        </div>

        <div className="form-grid two">
          {mode === "sweep" ? (
            chanSweep ? (
              <>
                <NumberField
                  label="Gate bias"
                  value={base}
                  onChange={setBase}
                  units={source === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
                  hint={`${driver} holds this while ${chan} sweeps`}
                />
                <NumberField
                  label="Channel start"
                  value={chanStart}
                  onChange={setChanStart}
                  units={chanSource === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
                />
                <NumberField
                  label="Channel stop"
                  value={chanStop}
                  onChange={setChanStop}
                  units={chanSource === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
                />
                <NumberField
                  label="Points"
                  value={chanPoints}
                  onChange={setChanPoints}
                  units={[{ label: "", scale: 1 }]}
                />
                <NumberField label="Dwell" value={chanDwell} onChange={setChanDwell} units={MS} />
              </>
            ) : (
              <>
                <NumberField
                  label="Gate start"
                  value={sweepStart}
                  onChange={setSweepStart}
                  units={source === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
                />
                <NumberField
                  label="Gate stop"
                  value={sweepStop}
                  onChange={setSweepStop}
                  units={source === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
                />
                <NumberField
                  label="Points"
                  value={sweepPoints}
                  onChange={setSweepPoints}
                  units={[{ label: "", scale: 1 }]}
                />
                <NumberField label="Dwell" value={dwell} onChange={setDwell} units={MS} />
              </>
            )
          ) : (
            <NumberField
              label={mode === "pulse" ? "Base" : "Level"}
              value={base}
              onChange={setBase}
              units={source === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
            />
          )}
          {mode === "pulse" ? (
            <>
              <NumberField
                label="Peak"
                value={peak}
                onChange={setPeak}
                units={source === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
              />
              <NumberField label="Width" value={width} onChange={setWidth} units={MS} />
              <NumberField label="Period" value={period} onChange={setPeriod} units={MS} />
              <NumberField label="Delay" value={delay} onChange={setDelay} units={MS} />
              <NumberField label="Aperture" value={aperture} onChange={setAperture} units={MS} hint="The pulse drive's own integration window — it has to fit inside the pulse, so it replaces the Filtering card's integration time here." />
              <NumberField
                label="Pre series"
                value={preMs}
                onChange={setPreMs}
                units={MS}
                hint="baseline before the first pulse: the run samples this long before starting the train — needs the Continuous readback"
              />
              <NumberField
                label="Post series"
                value={postMs}
                onChange={setPostMs}
                units={MS}
                hint="recovery after the last pulse: the run keeps sampling this long after the train ends"
              />
            </>
          ) : null}
          <NumberField
            label="Drive compliance"
            value={compliance}
            onChange={setCompliance}
            units={source === "VOLT" ? CURRENT_UNITS : VOLTAGE_UNITS}
          />
        </div>

        {mode === "pulse" ? (
          <PulsePreview
            base={base}
            peak={peak}
            width={width}
            period={period}
            delay={delay}
            source={source}
            aperture={aperture}
          />
        ) : null}

        <div className="segmented-group">
          <span className="segmented-label">
            Source measure {activeChannel} ·{" "}
            {chanSweep
              ? chanSource === "VOLT"
                ? "sweeps V, reads I"
                : "sweeps I, reads V"
              : chanSource === "VOLT"
                ? "biases V, reads I"
                : "biases I, reads V"}
          </span>
          <Segmented
            value={chanSource}
            onChange={(value) => setChanSource(value as SourceFunc)}
            options={[
              { value: "VOLT", label: "Bias V" },
              { value: "CURR", label: "Bias I" },
            ]}
          />
        </div>

        <div className="form-grid two">
          {!chanSweep ? (
            <NumberField
              label="Channel level"
              value={chanLevel}
              onChange={setChanLevel}
              units={chanSource === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
            />
          ) : null}
          <NumberField
            label="Channel compliance"
            value={chanCompliance}
            onChange={setChanCompliance}
            units={chanSource === "VOLT" ? CURRENT_UNITS : VOLTAGE_UNITS}
          />
          {continuous ? (
            <>
              <NumberField
                label="Read interval"
                value={readInterval}
                onChange={setReadInterval}
                units={MS}
              />
              <NumberField
                label="Span"
                value={span}
                onChange={setSpan}
                units={[
                  { label: "ms", scale: 1 },
                  { label: "s", scale: 1000 },
                ]}
                hint={spanInfo}
              />
            </>
          ) : null}
          {mode !== "sweep" ? (
            <NumberField
              label={
                mode === "pulse"
                  ? "Pulses"
                  : continuous
                    ? "Reads"
                    : chanAc.enabled && squareAc
                      ? "Cycles"
                      : "Samples"
              }
              value={count}
              onChange={setCount}
              units={[{ label: "", scale: 1 }]}
              hint={
                chanAc.enabled && squareAc && !continuous
                  ? "cycles of the channel's square wave — two readings each"
                  : undefined
              }
            />
          ) : null}
          {mode === "dc" && !continuous ? (
            <NumberField
              label="Sample interval"
              value={interval}
              onChange={setIntervalMs}
              units={MS}
            />
          ) : null}
        </div>

        {/* AC belongs to the measuring card only -- the driver's level is what
            the run programs, so a wave there would be measuring the generator.
            The wave selector sits *outside* the DC/AC toggle on purpose: with it
            inside, a panel opened in a sweep or a pulse train showed a dead AC
            button and no way to reach the shape that would have worked (the
            chooser only rendered once AC was already on, which it could not be).
            Pick the wave first, then the toggle unlocks if that wave can ride
            the drive on screen. */}
        <div className="wire-select">
          <span className="wire-select-label">Wave</span>
          <Segmented
            value={chanAcMode}
            onChange={(next) => setChanAcMode(next as "sine" | "pulse")}
            options={[
              { value: "sine", label: "Sine" },
              { value: "pulse", label: "Pulse (square)" },
            ]}
          />
          {squareAc && mode === "sweep" ? (
            <NumberField
              label="Cycles per step"
              value={chanAcCycles}
              onChange={setChanAcCycles}
              units={[{ label: "", scale: 1 }]}
              hint={`2 readings per cycle at ${chanAc.frequency} Hz — one block per gate step`}
            />
          ) : null}
        </div>
        <AcFields
          value={chanAc}
          onChange={(patch) => setChanAc((prev) => ({ ...prev, ...patch }))}
          units={chanSource === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
          intervalMs={squareAc ? undefined : mode === "dc" ? interval : readInterval}
          label={`AC on the measuring card ${chan}`}
          disabled={!acUsable}
          showFields={squareAc}
        />
        {squareAc && chanAc.enabled ? (
          <p className="hint-text">
            The card generates a {chanAc.frequency} Hz square wave of ±
            {chanAc.amplitude} around its bias, two readings per cycle (one at the
            middle of each phase), clocked by its own pulse generator — so the
            frequency is exact and does not depend on the sample interval. Its
            window is the Filtering card's integration time, clamped to the phase;
            the generator stops at 10 kHz (50 µs minimum pulse width).
            {mode === "pulse" && !continuous
              ? ` Across the gate train each reading is labelled with the gate level it landed in, so the cycles inside a pulse and the ones between pulses are two separate amplitude measurements — ${acPerPhase.toFixed(1)} cycles per gate phase at this frequency.`
              : continuous
                ? ` Continuous reads at ${readInterval} ms are the trace of the wave: ${acPerCycle.toFixed(1)} points per cycle, each stamped with the half of the wave it integrated over and the gate level in force.`
                : ""}
          </p>
        ) : null}
        {acReason ? (
          <p className={acBlocked ? "warn-text" : "hint-text"}>
            {acBlocked ? `AC is on for ${chan}, but ` : ""}
            {acReason}{" "}
            {!squareAc ? (
              <button
                type="button"
                className="btn subtle"
                onClick={() => {
                  setMode("dc");
                  setReadMode("gated");
                }}
              >
                Switch to Constant + Per drive
              </button>
            ) : null}
          </p>
        ) : null}

        <Toggle checked={outputOff} onChange={setOutputOff} label="Outputs off when finished" />

        <div className="wire-select">
          <span className="wire-select-label">Wiring</span>
          <Segmented
            value={wire}
            onChange={setWire}
            options={[
              { value: "2W", label: "2-wire" },
              { value: "4W", label: "4-wire" },
            ]}
          />
        </div>

        <p className="hint-text">
          {chanSweep
            ? `Output curve: ${chan} ramps ${chanSource === "VOLT" ? "its voltage" : "its current"} from ${chanStart} to ${chanStop} in ${chanPoints} steps, reading the channel at every step, while ${driver} holds the gate at ${base} ${source === "VOLT" ? "V" : "A"} — the I–V sweep with a gate bias, plotted against the channel level.`
            : continuous
              ? `Continuous: ${chan} is read back to back at the read interval while ${driveLabel} runs, so the trace is the channel response in time — pulses show up as periodic bumps. ${
                  span > 0
                    ? `Span ${(span / 1000).toFixed(3)} s (${spanInfo}).`
                    : "Span 0 keeps looking for as long as the drive lasts."
                } The plot keeps the newest 20 000 points; the CSV keeps every row.`
              : `Gated: one channel point per ${mode === "sweep" ? "gate step" : mode === "pulse" ? "gate pulse" : "sample interval"}, integrated inside the drive.`}
        </p>

        {/* Where the integration time comes from, said before the run instead of
            discovered from a quiet trace that never got quieter. */}
        <p className="hint-text">
          {mode === "pulse"
            ? `Integration time: the ${formatMs(aperture)} ms aperture above. A pulse drive owns its own window — it has to fit inside the ${formatMs(width)} ms pulse — so the Filtering card's integration time does not apply to this drive.`
            : benchApertureMs > 0
              ? `Integration time: ${formatMs(benchApertureMs)} ms, the Filtering card's setting — the same one the Source/Measure tab applies. It is shortened if the sample spacing here is tighter than it.`
              : "Integration time: auto, chosen by the instrument for each range. Set one in the Filtering card below and this drive measures with it too."}
        </p>

        {timingError ? <p className="warn-text">{timingError}</p> : null}
        {!bothConnected ? (
          <p className="warn-text">
            connect both units — the source-measure side ({chan}) and the gate driver ({driver})
          </p>
        ) : null}

        {gate.params ? (
          <div className="sweep-summary">
            <span>
              <em>points</em> {gate.rows.length}
            </span>
            <span>
              <em>drive</em>{" "}
              {gate.mode === "sweep" && gate.sweepTarget === "channel" ? (
                <>
                  {gate.channel ?? "—"} sweeps{" "}
                  {gate.params?.start ?? ""} → {gate.params?.stop ?? ""} ·{" "}
                  {gate.gate ?? "—"} gate at {gate.params?.base ?? ""}
                </>
              ) : (
                <>
                  {gate.gate ?? "—"} ·{" "}
                  {gate.mode === "sweep"
                    ? `sweep ${gate.params?.start ?? ""} → ${gate.params?.stop ?? ""}`
                    : gate.mode === "dc"
                      ? "constant"
                      : "pulse"}
                </>
              )}
            </span>
            <span>
              <em>read</em>{" "}
              {gate.readMode === "continuous"
                ? gate.achieved_ms
                  ? `continuous · ${gate.achieved_ms.toFixed(1)} ms achieved`
                  : "continuous"
                : "per drive"}
            </span>
            <span>
              <em>span</em>{" "}
              {gate.span_ms
                ? `${(gate.span_ms / 1000).toFixed(2)} s`
                : gate.readMode === "continuous"
                  ? "drive length"
                  : "—"}
            </span>
            {/* What the run integrated over: the pulse's own window, or the
                Filtering card's integration time, or the instrument's choice. */}
            <span>
              <em>integration</em>{" "}
              {gate.aperture_ms ? `${formatMs(gate.aperture_ms)} ms` : "auto"}
            </span>
            <span>
              <em>start skew</em>{" "}
              {gate.readMode === "continuous" || gate.skew_ms === null
                ? "—"
                : `${gate.skew_ms.toFixed(3)} ms`}
            </span>
            <span>
              <em>state</em> {running ? "running" : gate.aborted ? "stopped" : "complete"}
            </span>
          </div>
        ) : null}

        {running ? (
          <div className="progress">
            <div
              className="progress-fill"
              style={{
                width: `${Math.min(100, (state.job.progress / Math.max(state.job.total, 1)) * 100)}%`,
              }}
            />
          </div>
        ) : null}
      </Panel>

      {/* Same card as the Source/Measure tab, in the same place: the filter is
          in force for every measurement, and a 3-gate run is no exception --
          every channel sample is filtered before R and the CSV row come off
          it.  Having it here means a gate run can be set up (and its noise
          judged) without leaving the tab.  The instrument half still cannot
          move during a run: a pulse or gate run's integration window is part
          of its timing, so gate runs keep their own aperture. */}
      <FilterPanel app={app} />

      <Panel
        title={chanSweepRun ? "Output curve" : "Channel response"}
        subtitle={`${
          chanSweepRun
            ? `${gate.rows.length} points · ${gate.channel ?? chan} swept${
                gate.params?.base != null ? ` · gate at ${gate.params.base}` : ""
              }`
            : `${gate.rows.length} points${gate.channel ? ` · measured on ${gate.channel}` : ""}`
        }${filterLabel(state.filters) ? ` · filtered (${filterLabel(state.filters)})` : ""}`}
        className="plot-panel"
        actions={
          <div className="plot-controls">
            <button
              type="button"
              className="btn subtle"
              disabled={!gate.runId}
              onClick={() => actions.download("gates", "gates.csv")}
            >
              All gates
            </button>
            <SavePlotButtons
              onPng={exportPng}
              onCsv={exportRun}
              disabled={!plotted}
              plots={hasResistance ? (drivePoints.length > 1 && timeAxis ? 3 : 2) : 1}
            />
            <button type="button" className="btn subtle" onClick={actions.clearGate}>
              Clear
            </button>
          </div>
        }
      >
        {canPlotDrive ? (
          <div className="segmented-group">
            <span className="segmented-label">Plot against</span>
            <Segmented
              value={timeAxis ? "time" : "drive"}
              onChange={(value) => setXAxis(value as "time" | "drive")}
              options={[
                { value: "time", label: "Time" },
                {
                  value: "drive",
                  label: chanSweepRun ? "Channel level" : "Gate level",
                },
              ]}
            />
          </div>
        ) : null}

        {drivePoints.length > 1 && timeAxis ? (
          <Plot
            series={driveSeries}
            xLabel={xLabel}
            yLabel="Gate drive"
            height={130}
            empty="no drive programmed"
            xRange={timeRange}
            xFormat={xFormat}
            yFormat={(value) => axisTick(value, source === "VOLT" ? "V" : "A")}
          />
        ) : null}

        <Plot
          series={series}
          xLabel={xLabel}
          yLabel={`Channel ${activeChanSource === "VOLT" ? "current" : "voltage"}`}
          height={300}
          xRange={timeRange}
          empty={
            bothConnected
              ? "configure the drive and press Run"
              : "connect both units to run a 3-gate measurement"
          }
          xFormat={xFormat}
          yFormat={(value) => axisTick(value, measuredUnit)}
        />

        {hasResistance ? (
          <div className="plot-sub">
            <div className="plot-sub-head">
              <span className="segmented-label">Resistance from the measured V/I pair</span>
              <button
                type="button"
                className={`btn subtle${logR ? " is-on" : ""}`}
                onClick={() => setLogR(!logR)}
                title="Log scale keeps a wide resistance range readable"
              >
                {logR ? "log R" : "linear R"}
              </button>
            </div>
            <Plot
              series={resistanceSeries}
              xLabel={xLabel}
              yLabel="R (Ω)"
              height={220}
              logY={logR}
              xRange={timeRange}
              empty="no resistance in this run"
              xFormat={xFormat}
              yFormat={(value) => axisTick(value, "Ω")}
            />
          </div>
        ) : null}

        {gate.warning ? <p className="warn-text">{gate.warning}</p> : null}

        <div className="pulse-stats">
          {gate.stats ? (
            <div className="pulse-stat-card">
              <header>
                <span className={`unit-tag dev-${(gate.channel ?? "b").toLowerCase()}`}>
                  {gate.channel ?? "?"}
                </span>
                <strong>{gate.stats.n} points</strong>
              </header>
              <div className="kv-grid">
                <span>
                  <em>mean</em> {si(gate.stats.mean, measuredUnit)}
                </span>
                <span>
                  <em>min</em> {si(gate.stats.min, measuredUnit)}
                </span>
                <span>
                  <em>max</em> {si(gate.stats.max, measuredUnit)}
                </span>
                <span>
                  <em>σ</em> {si(gate.stats.std, measuredUnit)}
                </span>
                <span>
                  <em>R ≈</em> {si(resistance, "Ω")}
                </span>
                {gate.windows ? (
                  <>
                    <span>
                      <em>pre</em> {si(gate.windows.pre.mean, measuredUnit)} over{" "}
                      {gate.windows.pre.ms.toFixed(3)} ms ({gate.windows.pre.n})
                    </span>
                    <span>
                      <em>pulse</em> {si(gate.windows.pulse.mean, measuredUnit)} over{" "}
                      {gate.windows.pulse.ms.toFixed(3)} ms ({gate.windows.pulse.n})
                    </span>
                    <span>
                      <em>post</em> {si(gate.windows.post.mean, measuredUnit)} over{" "}
                      {gate.windows.post.ms.toFixed(3)} ms ({gate.windows.post.n})
                    </span>
                  </>
                ) : null}
                <span>
                  <em>mode</em>{" "}
                  {gate.mode === "sweep"
                    ? "gate sweep"
                    : gate.mode === "dc"
                      ? "constant drive"
                      : "pulse drive"}
                  {gate.readMode === "continuous" ? " · continuous" : ""}
                </span>
                {/* Which filter these numbers came through.  The stats are
                    computed from what the backend published, so they are as
                    filtered as the trace next to them -- saying "off" makes a
                    raw run look raw on purpose. */}
                <span>
                  <em>filter</em> {filterLabel(state.filters) || "off"}
                </span>
                {gate.ac ? (
                  <span>
                    <em>R ac</em>{" "}
                    {gate.ac.blocks
                      ? `${gate.ac.blocks.length} blocks @ ${si(gate.ac.frequency, "Hz")}`
                      : si(gate.ac.r_ac, "Ω")}
                  </span>
                ) : null}
                {gate.ac && !gate.ac.blocks ? (
                  <>
                    <span>
                      <em>V ac</em> {si(gate.ac.v_ac, "V")}
                    </span>
                    <span>
                      <em>I ac</em> {si(gate.ac.i_ac, "A")}
                    </span>
                    <span>
                      <em>f</em> {si(gate.ac.frequency, "Hz")}
                    </span>
                  </>
                ) : null}
              </div>
            </div>
          ) : null}
        </div>
      </Panel>
    </div>
  );
}
