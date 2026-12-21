import { useEffect, useMemo, useRef } from "react";
import NumberField from "./NumberField";
import Plot from "./Plot";
import SavePlotButtons from "./SavePlotButtons";
import { filterLabel } from "./FilterPanel";
import TargetSelect, { targetLabel } from "./TargetSelect";
import { Panel, Segmented, Toggle } from "./ui";
import { downloadCsv, timestampSlug } from "../lib/csv";
import { downloadPlotsPng } from "../lib/plotPng";
import { axisTick, CURRENT_UNITS, si, VOLTAGE_UNITS } from "../lib/format";
import { hasTabStored, useStored } from "../lib/persist";
import type { AppApi } from "../hooks/useApp";
import type { SeriesRow, SourceFunc, SweepDirection, WireMode } from "../lib/types";

const PRESETS: { label: string; start: number; stop: number; points: number; source: SourceFunc }[] = [
  { label: "0 → 1 V", start: 0, stop: 1, points: 41, source: "VOLT" },
  { label: "0 → 5 V", start: 0, stop: 5, points: 51, source: "VOLT" },
  { label: "−1 → 1 V", start: -1, stop: 1, points: 41, source: "VOLT" },
  { label: "0 → 10 mA", start: 0, stop: 10e-3, points: 41, source: "CURR" },
];

export default function SweepTab({ app }: { app: AppApi }) {
  const { state, sweep, actions, busy } = app;
  const [source, setSource] = useStored<SourceFunc>("sweep.source", "VOLT");
  const [direction, setDirection] = useStored<SweepDirection>("sweep.direction", "forward");
  const [start, setStart] = useStored<number>("sweep.start", 0);
  const [stop, setStop] = useStored<number>("sweep.stop", 1);
  const [points, setPoints] = useStored<number>("sweep.points", 41);
  const [delayMs, setDelayMs] = useStored<number>("sweep.delay_ms", 20);
  const [compliance, setCompliance] = useStored<number>("sweep.compliance", 1e-3);
  const [autoRange, setAutoRange] = useStored<boolean>("sweep.auto_range", true);
  const [wire, setWire, applyWire] = useStored<WireMode>("sweep.wire", "2W");
  const [outputOff, setOutputOff] = useStored<boolean>("sweep.output_off", true);
  const [yMetric, setYMetric] = useStored<"measured" | "ohms">("sweep.y_metric", "measured");
  const [logY, setLogY] = useStored<boolean>("sweep.log_y", false);

  // Keep the stored wiring; follow the bench only when it changes under us,
  // and take the bench value on a first visit.
  const appliedWire = useRef<string | null>(null);
  useEffect(() => {
    if (!state?.settings.wire) return;
    if (state.settings.wire === appliedWire.current) return;
    const firstVisit = appliedWire.current === null;
    appliedWire.current = state.settings.wire;
    if (firstVisit && hasTabStored("sweep.source")) return;
    applyWire(state.settings.wire);
  }, [state?.settings.wire]);

  const devices = useMemo(
    () =>
      (["A", "B"] as const).filter(
        (letter) => state?.devices[letter].connected && sweep.rows[letter].length > 0,
      ),
    [state?.devices.A.connected, state?.devices.B.connected, sweep.rows],
  );

  const activeSource: SourceFunc = sweep.runId ? sweep.source : source;
  const measuredIsCurrent = activeSource === "VOLT";

  const series = useMemo(() => {
    const value = (row: SeriesRow) =>
      yMetric === "ohms"
        ? row.ohms ?? Number.NaN
        : measuredIsCurrent
          ? row.amps
          : row.volts;
    return devices.flatMap((letter) => {
      const color = letter === "A" ? "var(--dev-a)" : "var(--dev-b)";
      const rows = sweep.rows[letter];
      // a double sweep is plotted leg by leg, so the way back is visibly its
      // own trace instead of retracing the forward curve invisibly
      const split = rows.some((row) => row.leg === "rev");
      const legs = split
        ? ([
            { key: "fwd", label: " forward", dashed: false },
            { key: "rev", label: " reverse", dashed: true },
          ] as const)
        : ([{ key: null, label: "", dashed: false }] as const);
      return legs
        .map((leg) => ({
          name: `Device ${letter}${leg.label}`,
          color,
          dashed: leg.dashed,
          points: rows
            .filter((row) => (leg.key ? row.leg === leg.key : true))
            .map((row) => ({ x: row.x, y: value(row) })),
        }))
        .filter((line) => line.points.length > 0);
    });
  }, [devices, sweep.rows, measuredIsCurrent, yMetric]);

  if (!state) return null;

  const connectedUnits = (["A", "B"] as const).filter(
    (letter) => state.devices[letter].connected,
  );
  const selectedUnits = connectedUnits.filter((letter) =>
    state.settings.targets.includes(letter),
  );
  const connected = connectedUnits.length > 0;
  const armed = selectedUnits.length > 0;
  const running = sweep.running && state.job.state === "running";
  const targetText = targetLabel(state.settings.targets, connectedUnits);

  const run = () =>
    actions.runSweep({
      source,
      direction,
      start,
      stop,
      points,
      delay_ms: delayMs,
      compliance,
      auto_range: autoRange,
      output_off: outputOff,
      wire,
      sync_mode: state.settings.sync_mode,
    });

  const exportRun = () => {
    if (!sweep.runId) return;
    const rows: (string | number | null)[][] = [
      ["device", "index", "leg", "source_value", "volts", "amps", "ohms", "watts"],
    ];
    (["A", "B"] as const).forEach((letter) => {
      sweep.rows[letter].forEach((row) => {
        rows.push([
          letter,
          row.index,
          row.leg ?? "fwd",
          row.x,
          row.volts,
          row.amps,
          row.ohms,
          row.watts,
        ]);
      });
    });
    downloadCsv(`sweep-${sweep.runId}-${timestampSlug()}.csv`, rows);
  };

  const yUnit = yMetric === "ohms" ? "Ω" : measuredIsCurrent ? "A" : "V";
  const runDirection = sweep.params?.direction ?? "forward";
  const sourceUnit = activeSource === "VOLT" ? "V" : "A";
  const plotted = series.some((line) => line.points.some((point) => Number.isFinite(point.y)));

  const exportPng = () =>
    downloadPlotsPng(`sweep-${sweep.runId}-${timestampSlug()}`, {
      title: "I–V sweep",
      subtitle: `${activeSource === "VOLT" ? "Voltage" : "Current"} ramp · ${targetText} · ${
        yMetric === "ohms" ? "resistance" : measuredIsCurrent ? "measured current" : "measured voltage"
      }`,
      note: `run ${sweep.runId} · ${runDirection} · ${sweep.rows.A.length + sweep.rows.B.length} points · keysight-connect`,
      plots: [
        {
          series,
          xLabel: activeSource === "VOLT" ? "Voltage (V)" : "Current (A)",
          yLabel: yMetric === "ohms" ? "Resistance" : measuredIsCurrent ? "Current" : "Voltage",
          logY,
          yFormat: (value) => axisTick(value, yUnit),
          empty: "no sweep data",
        },
      ],
    });

  return (
    <div className="tab-body sweep-tab">
      <Panel
        title="I–V sweep"
        subtitle={
          selectedUnits.length > 1
            ? "Instrument-paced linear ramp, both units in lockstep"
            : `Instrument-paced linear ramp on ${targetText}`
        }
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
              disabled={!armed || running || busy === "sweep"}
              onClick={run}
            >
              Run sweep
            </button>
          </div>
        }
      >
        <TargetSelect app={app} />

        <Segmented
          value={source}
          onChange={(next) => {
            setSource(next);
            setStart(next === "VOLT" ? 0 : 0);
            setStop(next === "VOLT" ? 1 : 1e-3);
            setCompliance(next === "VOLT" ? 1e-3 : 1);
          }}
          options={[
            { value: "VOLT", label: "Source V" },
            { value: "CURR", label: "Source I" },
          ]}
        />

        <div className="wire-select">
          <span className="wire-select-label">Direction</span>
          <Segmented
            value={direction}
            onChange={setDirection}
            options={[
              { value: "forward", label: "Forward" },
              { value: "reverse", label: "Reverse" },
              { value: "double", label: "Double" },
            ]}
          />
        </div>

        <div className="form-grid two">
          <NumberField
            label="Start"
            value={start}
            onChange={setStart}
            units={source === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
          />
          <NumberField
            label="Stop"
            value={stop}
            onChange={setStop}
            units={source === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
          />
          <NumberField label="Points" value={points} onChange={setPoints} units={[{ label: "", scale: 1 }]} />
          <NumberField
            label="Dwell per point"
            value={delayMs}
            onChange={setDelayMs}
            units={[
              { label: "ms", scale: 1 },
              { label: "s", scale: 1000 },
            ]}
          />
          <NumberField
            label="Compliance"
            value={compliance}
            onChange={setCompliance}
            units={source === "VOLT" ? CURRENT_UNITS : VOLTAGE_UNITS}
          />
        </div>

        <div className="toggle-row">
          <Toggle checked={autoRange} onChange={setAutoRange} label="Auto range" />
          <Toggle checked={outputOff} onChange={setOutputOff} label="Output off after" />
        </div>

        <div className="toggle-row">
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
        </div>

        <div className="preset-row">
          {PRESETS.map((preset) => (
            <button
              key={preset.label}
              type="button"
              className="chip-button"
              onClick={() => {
                setSource(preset.source);
                setStart(preset.start);
                setStop(preset.stop);
                setPoints(preset.points);
              }}
            >
              {preset.label}
            </button>
          ))}
        </div>

        {sweep.params ? (
          <div className="sweep-summary">
            <span>
              <em>range</em>{" "}
              {runDirection === "reverse"
                ? `${si(sweep.params.stop, sourceUnit)} → ${si(sweep.params.start, sourceUnit)}`
                : runDirection === "double"
                  ? `${si(sweep.params.start, sourceUnit)} → ${si(sweep.params.stop, sourceUnit)} → ${si(sweep.params.start, sourceUnit)}`
                  : `${si(sweep.params.start, sourceUnit)} → ${si(sweep.params.stop, sourceUnit)}`}
            </span>
            <span>
              <em>mode</em>{" "}
              {runDirection === "double" ? "double (2 legs)" : `single ${runDirection}`}
            </span>
            {runDirection === "double" ? (
              <span>
                <em>legs</em> fwd{" "}
                {sweep.rows.A.filter((row) => (row.leg ?? "fwd") === "fwd").length}
                {" / "}rev {sweep.rows.A.filter((row) => row.leg === "rev").length}
              </span>
            ) : null}
            <span>
              <em>points</em> {sweep.params.points}
            </span>
            <span>
              <em>state</em>{" "}
              {running
                ? `${state.job.progress}/${state.job.total}`
                : sweep.aborted
                  ? "stopped"
                  : "complete"}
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

        <p className="hint-text">
          Forward ramps start → stop, reverse ramps stop → start, and double does both back to
          back (2 × points, turnaround sampled twice).{" "}
          {selectedUnits.length > 1
            ? `Both outputs (${targetText.replace("SMU ", "")}) switch on for the sweep`
            : `${targetText}'s output switches on for the sweep`}
          {outputOff ? " and off when it ends" : " and stay on"}. Every point is written to{" "}
          <code>sweeps.csv</code>.
        </p>
      </Panel>

      <Panel
        title="Curve"
        subtitle={`${sweep.rows.A.length + sweep.rows.B.length} points acquired${
          filterLabel(state.filters) ? ` · filtered (${filterLabel(state.filters)})` : ""
        }`}
        className="plot-panel"
        actions={
          <div className="plot-controls">
            <Segmented
              value={yMetric}
              onChange={setYMetric}
              options={[
                { value: "measured", label: measuredIsCurrent ? "I" : "V" },
                { value: "ohms", label: "R" },
              ]}
            />
            <Toggle checked={logY} onChange={setLogY} label="log" />
            <span className="divider" />
            <button
              type="button"
              className="btn subtle"
              disabled={!sweep.runId}
              onClick={() => actions.download("sweeps", "sweeps.csv")}
            >
              All sweeps
            </button>
            <SavePlotButtons onPng={exportPng} onCsv={exportRun} disabled={!plotted} />
            <button type="button" className="btn subtle" onClick={actions.clearSweep}>
              Clear
            </button>
          </div>
        }
      >
        <Plot
          series={series}
          xLabel={activeSource === "VOLT" ? "Voltage (V)" : "Current (A)"}
          yLabel={yMetric === "ohms" ? "Resistance" : measuredIsCurrent ? "Current" : "Voltage"}
          logY={logY}
          height={360}
          empty={connected ? "configure a sweep and press Run" : "no instrument connected"}
          xFormat={(value) => si(value, activeSource === "VOLT" ? "V" : "A", 3)}
          yFormat={(value) => axisTick(value, yUnit)}
        />

        {devices.length ? (
          <div className="sweep-table">
            <div className="sweep-table-head">
              <span>unit</span>
              <span>points</span>
              <span>final {activeSource === "VOLT" ? "V" : "I"}</span>
              <span>final {yMetric === "ohms" ? "R" : measuredIsCurrent ? "I" : "V"}</span>
              <span>min</span>
              <span>max</span>
            </div>
            {devices.map((letter) => {
              const rows = sweep.rows[letter];
              const values = rows
                .map((row) => (yMetric === "ohms" ? row.ohms : measuredIsCurrent ? row.amps : row.volts))
                .filter((value): value is number => value !== null && Number.isFinite(value));
              const last = rows[rows.length - 1];
              return (
                <div className="sweep-table-row" key={letter}>
                  <span className={`unit-tag dev-${letter.toLowerCase()}`}>{letter}</span>
                  <span>{rows.length}</span>
                  <span>{si(last?.x, activeSource === "VOLT" ? "V" : "A")}</span>
                  <span>
                    {si(
                      yMetric === "ohms" ? last?.ohms : measuredIsCurrent ? last?.amps : last?.volts,
                      yUnit,
                    )}
                  </span>
                  <span>{si(values.length ? Math.min(...values) : null, yUnit)}</span>
                  <span>{si(values.length ? Math.max(...values) : null, yUnit)}</span>
                </div>
              );
            })}
          </div>
        ) : null}
      </Panel>
    </div>
  );
}

