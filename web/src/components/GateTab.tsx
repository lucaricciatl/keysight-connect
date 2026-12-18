import { useMemo, useState } from "react";
import NumberField from "./NumberField";
import Plot from "./Plot";
import PulsePreview from "./PulsePreview";
import { Panel, Segmented, Toggle } from "./ui";
import { downloadCsv, timestampSlug } from "../lib/csv";
import { axisTick, CURRENT_UNITS, measureUnit, si, VOLTAGE_UNITS } from "../lib/format";
import { useStored } from "../lib/persist";
import type { AppApi } from "../hooks/useApp";
import type { DeviceLetter, SourceFunc, WireMode } from "../lib/types";

const MS = [
  { label: "ms", scale: 1 },
  { label: "µs", scale: 1e-3 },
];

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
  // How long to keep looking, in ms.  0 = as long as the gate drive runs.
  const [span, setSpan] = useStored<number>("gate.span_ms", 0);
  const [logR, setLogR] = useState(false);
  // Read the run as a time trace (default) or, on a gate sweep, as a transfer
  // curve against the gate level.
  const [xAxis, setXAxis] = useStored<"time" | "drive">("gate.x_axis", "time");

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
  const continuous = readMode === "continuous";

  const timingError =
    mode === "pulse" && aperture > width
      ? "Aperture cannot be wider than the pulse"
      : mode === "pulse" && delay + width >= period
        ? "Delay + width must fit inside the period"
        : null;

  // Which way to read the run.  Time is the default in every mode: a per-drive
  // pulse run plotted against the gate level stacks every point on one vertical
  // line, because the drive is the same for all of them.  Only a gate sweep
  // has a varying drive, so only there is the transfer curve offered.
  const plottedMode = gate.runId ? gate.mode : mode;
  const canPlotDrive = plottedMode === "sweep";
  const timeAxis = !canPlotDrive || xAxis === "time";

  const xOf = (row: { t?: number; drive?: number; x?: number; index: number }) =>
    timeAxis
      ? typeof row.t === "number"
        ? row.t
        : row.index
      : typeof row.drive === "number"
        ? row.drive
        : typeof row.x === "number"
          ? row.x
          : row.index;

  const series = useMemo(
    () => [
      {
        name: `Channel ${activeChannel}`,
        color: activeChannel === "A" ? "var(--dev-a)" : "var(--dev-b)",
        points: gate.rows.map((row) => ({ x: xOf(row), y: row.measured })),
      },
    ],
    [gate.rows, activeChannel, timeAxis],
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
      },
    ],
    [gate.rows, activeChannel, logR, timeAxis],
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
    : `Gate ${activeChanSource === "VOLT" ? "voltage" : "current"}`;
  const xFormat = (value: number) =>
    timeAxis
      ? `${value.toFixed(value < 1 ? 3 : 2)} s`
      : axisTick(value, activeChanSource === "VOLT" ? "V" : "A");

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
      read_mode: readMode,
      read_interval_ms: readInterval,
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
      count,
      start: sweepStart,
      stop: sweepStop,
      points: sweepPoints,
      dwell_ms: dwell,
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
              <NumberField label="Aperture" value={aperture} onChange={setAperture} units={MS} />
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
            {chanSource === "VOLT" ? "biases V, reads I" : "biases I, reads V"}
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
          <NumberField
            label="Channel level"
            value={chanLevel}
            onChange={setChanLevel}
            units={chanSource === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
          />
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
              label={mode === "pulse" ? "Pulses" : continuous ? "Reads" : "Samples"}
              value={count}
              onChange={setCount}
              units={[{ label: "", scale: 1 }]}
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
          {continuous
            ? `Continuous: ${chan} is read back to back at the read interval while ${driveLabel} runs, so the trace is the channel response in time — pulses show up as periodic bumps. ${
                span > 0
                  ? `Span ${(span / 1000).toFixed(3)} s (${spanInfo}).`
                  : "Span 0 keeps looking for as long as the drive lasts."
              } The plot keeps the newest 20 000 points; the CSV keeps every row.`
            : `Gated: one channel point per ${mode === "sweep" ? "gate step" : mode === "pulse" ? "gate pulse" : "sample interval"}, integrated inside the drive.`}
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
              <em>drive</em> {gate.gate ?? "—"} ·{" "}
              {gate.mode === "sweep"
                ? `sweep ${gate.params?.start ?? ""} → ${gate.params?.stop ?? ""}`
                : gate.mode === "dc"
                  ? "constant"
                  : "pulse"}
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

      <Panel
        title="Channel response"
        subtitle={`${gate.rows.length} points${gate.channel ? ` · measured on ${gate.channel}` : ""}`}
        className="plot-panel"
        actions={
          <div className="plot-controls">
            <button type="button" className="btn ghost" disabled={!gate.runId} onClick={exportRun}>
              Export run CSV
            </button>
            <button
              type="button"
              className="btn subtle"
              disabled={!gate.runId}
              onClick={() => actions.download("gates", "gates.csv")}
            >
              All gates
            </button>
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
                { value: "drive", label: "Gate level" },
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
                <span>
                  <em>mode</em>{" "}
                  {gate.mode === "sweep"
                    ? "gate sweep"
                    : gate.mode === "dc"
                      ? "constant drive"
                      : "pulse drive"}
                  {gate.readMode === "continuous" ? " · continuous" : ""}
                </span>
              </div>
            </div>
          ) : null}
        </div>
      </Panel>
    </div>
  );
}
