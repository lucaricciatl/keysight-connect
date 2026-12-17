import { useMemo } from "react";
import NumberField from "./NumberField";
import Plot from "./Plot";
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
 * Three-terminal measurement: one SMU drives the gate (pulse train or a
 * constant level) while the other holds its own bias and measures the channel.
 * The driver card is chosen here; the other card is the measuring side.
 */
export default function GateTab({ app }: { app: AppApi }) {
  const { state, gate, actions, busy } = app;
  const [driver, setDriver] = useStored<DeviceLetter>("gate.driver", "A");
  const [mode, setMode] = useStored<"pulse" | "dc" | "sweep">("gate.mode", "pulse");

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

  const channel = driver === "A" ? "B" : "A";
  if (!state) return null;

  const driverDev = state.devices[driver];
  const channelDev = state.devices[channel];
  const bothConnected = driverDev.connected && channelDev.connected;
  const running = gate.running && state.job.state === "running";
  const activeChanSource = gate.runId ? gate.chanSource : chanSource;
  const measuredUnit = measureUnit(activeChanSource);
  const activeChannel = gate.runId ? gate.channel ?? channel : channel;

  const timingError =
    mode === "pulse" && aperture > width
      ? "Aperture cannot be wider than the pulse"
      : mode === "pulse" && delay + width >= period
        ? "Delay + width must fit inside the period"
        : null;

  const series = useMemo(
    () => [
      {
        name: `Channel ${activeChannel}`,
        color: activeChannel === "A" ? "var(--dev-a)" : "var(--dev-b)",
        points: gate.rows.map((row) => ({
          x: gate.mode === "sweep" && typeof row.x === "number" ? row.x : row.index,
          y: row.measured,
        })),
      },
    ],
    [gate.rows, activeChannel, gate.mode],
  );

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
      mode,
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
      ["index", "gate_level", "volts", "amps", "ohms", "measured"],
      ...gate.rows.map((r) => [r.index, r.x ?? "", r.volts, r.amps, r.ohms, r.measured]),
    ];
    downloadCsv(`gate-${gate.runId}-${timestampSlug()}.csv`, rows);
  };

  return (
    <div className="tab-body gate-tab">
      <Panel
        title="3-gate measurement"
        subtitle="one SMU drives the gate, the other measures the channel"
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
          <span className="segmented-label">Driver</span>
          <Segmented
            value={driver}
            onChange={(value) => setDriver(value as DeviceLetter)}
            options={[
              { value: "A", label: "A drives" },
              { value: "B", label: "B drives" },
            ]}
          />
        </div>

        <div className="segmented-group">
          <span className="segmented-label">Drive mode</span>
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

        <div className="segmented-group">
          <span className="segmented-label">
            Measuring SMU {activeChannel} · {chanSource === "VOLT" ? "biases V, reads I" : "biases I, reads V"}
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
          {mode !== "sweep" ? (
            <NumberField
              label={mode === "pulse" ? "Pulses" : "Samples"}
              value={count}
              onChange={setCount}
              units={[{ label: "", scale: 1 }]}
            />
          ) : null}
          {mode === "dc" ? (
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

        {timingError ? <p className="warn-text">{timingError}</p> : null}
        {!bothConnected ? (
          <p className="warn-text">
            connect both units — the driver ({driver}) and the measuring side ({channel})
          </p>
        ) : null}

        {gate.params ? (
          <div className="sweep-summary">
            <span>
              <em>points</em> {gate.rows.length}
            </span>
            <span>
              <em>driver</em> {gate.gate ?? "—"} ·{" "}
              {gate.mode === "sweep"
                ? `sweep ${gate.params?.start ?? ""} → ${gate.params?.stop ?? ""}`
                : gate.mode === "dc"
                  ? "constant"
                  : "pulse"}
            </span>
            <span>
              <em>start skew</em>{" "}
              {gate.skew_ms === null ? "—" : `${gate.skew_ms.toFixed(3)} ms`}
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
        <Plot
          series={series}
          xLabel={
            gate.mode === "sweep"
              ? `Gate ${activeChanSource === "VOLT" ? "voltage" : "current"}`
              : gate.mode === "dc"
                ? "Sample"
                : "Pulse index"
          }
          yLabel={`Channel ${activeChanSource === "VOLT" ? "current" : "voltage"}`}
          height={300}
          empty={
            bothConnected
              ? "configure the drive and press Run"
              : "connect both units to run a 3-gate measurement"
          }
          xFormat={(value) =>
            gate.mode === "sweep"
              ? axisTick(value, activeChanSource === "VOLT" ? "V" : "A")
              : String(Math.round(value))
          }
          yFormat={(value) => axisTick(value, measuredUnit)}
        />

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
                </span>
              </div>
            </div>
          ) : null}
        </div>
      </Panel>
    </div>
  );
}
