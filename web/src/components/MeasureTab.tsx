import { useEffect, useMemo, useRef } from "react";
import NumberField from "./NumberField";
import Plot from "./Plot";
import Readout, { StatRow } from "./Readout";
import { Panel, Segmented, Toggle } from "./ui";
import {
  axisTick,
  CURRENT_UNITS,
  quantityLabel,
  quantityUnit,
  si,
  sourceUnit,
  VOLTAGE_UNITS,
  type UnitOption,
} from "../lib/format";
import { hasTabStored, useStored } from "../lib/persist";
import type { AppApi } from "../hooks/useApp";
import type { DeviceLetter, Quantity, Reading, SourceFunc, WireMode } from "../lib/types";

const DEVICE_COLORS: Record<DeviceLetter, string> = {
  A: "var(--dev-a)",
  B: "var(--dev-b)",
};

const LEVEL_UNITS: Record<SourceFunc, UnitOption[]> = {
  VOLT: VOLTAGE_UNITS,
  CURR: CURRENT_UNITS,
};

const LIMIT_UNITS: Record<SourceFunc, UnitOption[]> = {
  VOLT: CURRENT_UNITS,
  CURR: VOLTAGE_UNITS,
};

function pick(reading: Reading, quantity: Quantity): number {
  const value = reading[quantity];
  return value === null || value === undefined ? Number.NaN : value;
}

/** Compact millisecond label: 500 -> "500 ms", 1 -> "1 ms", 0.35 -> "0.35 ms". */
function fmtMs(ms: number): string {
  if (!Number.isFinite(ms)) return "–";
  if (ms >= 100) return `${Math.round(ms)} ms`;
  if (ms >= 10) return `${ms.toFixed(1)} ms`;
  return `${Number(ms.toPrecision(3))} ms`;
}

export default function MeasureTab({ app }: { app: AppApi }) {
  const { state, buffer, actions, busy } = app;
  const [source, setSource, applySource] = useStored<SourceFunc>("measure.source", "VOLT");
  const [level, setLevel, applyLevel] = useStored<number>("measure.level", 0.5);
  const [compliance, setCompliance, applyCompliance] =
    useStored<number>("measure.compliance", 1e-3);
  const [autoRange, setAutoRange, applyAutoRange] =
    useStored<boolean>("measure.auto_range", true);
  const [wire, setWire, applyWire] = useStored<WireMode>("measure.wire", "2W");
  const [intervalMs, setIntervalMs, applyInterval] =
    useStored<number>("measure.interval_ms", 100);
  // Live measurement defaults to resistance, derived from the same V/I pair
  // the instrument reports for each sample.
  const [quantity, setQuantity] = useStored<Quantity>("measure.quantity", "ohms");

  // A first visit mirrors the bench; once the user has typed here, the stored
  // numbers win and only a later *change* of the settings updates them. The
  // comparison is on content: every state refresh hands over a new object, and
  // reacting to its identity would overwrite the form every few seconds.
  const applied = useRef<string | null>(null);
  useEffect(() => {
    if (!state) return;
    const signature = JSON.stringify([state.settings, state.stream.interval_ms]);
    if (signature === applied.current) return;
    const firstVisit = applied.current === null;
    applied.current = signature;
    if (firstVisit && hasTabStored("measure.source")) return;
    applySource(state.settings.source);
    applyLevel(state.settings.level);
    applyCompliance(state.settings.compliance);
    applyAutoRange(state.settings.auto_range);
    applyWire(state.settings.wire);
    applyInterval(state.stream.interval_ms);
  }, [state?.settings, state?.stream.interval_ms]);

  const devices = useMemo(
    () => (["A", "B"] as const).filter((letter) => state?.devices[letter].connected),
    [state?.devices.A.connected, state?.devices.B.connected],
  );

  const series = useMemo(() => {
    const all = [...buffer.A, ...buffer.B];
    if (!all.length) return [];
    const start = Math.min(...all.map((reading) => Date.parse(reading.time)));
    return devices
      .filter((letter) => buffer[letter].length > 0)
      .map((letter) => ({
        name: `Device ${letter}`,
        color: letter === "A" ? "var(--dev-a)" : "var(--dev-b)",
        points: buffer[letter]
          .slice(-1500)
          .map((reading) => ({
            x: (Date.parse(reading.time) - start) / 1000,
            y: pick(reading, quantity),
          })),
      }));
  }, [buffer, quantity, devices]);

  // A log axis is only worth it when R actually spans decades (open circuit,
  // compliance); inside one decade it just hides the ticks.
  const logY = useMemo(() => {
    if (quantity !== "ohms") return false;
    const finite = [...buffer.A, ...buffer.B]
      .map((reading) => reading.ohms)
      .filter((value): value is number => typeof value === "number" && Number.isFinite(value) && value > 0);
    if (finite.length < 2) return false;
    return Math.max(...finite) / Math.min(...finite) >= 10;
  }, [buffer, quantity]);

  if (!state) return null;

  const connected = devices.length > 0;
  const anyOutput = devices.some((letter) => state.devices[letter].output);
  const sourceIsVoltage = source === "VOLT";

  const apply = () =>
    actions.configure({
      source,
      level,
      compliance,
      auto_range: autoRange,
      wire,
      sync_mode: state.settings.sync_mode,
    });

  return (
    <div className="tab-body measure-tab">
      <div className="measure-top">
        <Panel
          title="Source"
          subtitle="Applies to every connected unit"
          className="source-card"
          actions={
            <div className="plot-controls">
              <button
                type="button"
                className="btn ghost"
                onClick={() => actions.autoSetup()}
                disabled={!connected || busy === "configure"}
                title="Probe the DUT, then choose source function, level and compliance for it"
              >
                Auto setup
              </button>
              <button type="button" className="btn primary" onClick={apply} disabled={busy === "configure"}>
                Apply
              </button>
            </div>
          }
        >
          <Segmented
            value={source}
            onChange={(next) => {
              setSource(next);
              if (next !== source) {
                setLevel(next === "VOLT" ? 0.5 : 1e-3);
                setCompliance(next === "VOLT" ? 1e-3 : 1);
              }
            }}
            options={[
              { value: "VOLT", label: "Source V" },
              { value: "CURR", label: "Source I" },
            ]}
          />

          <div className="source-fields">
            <NumberField
              label={sourceIsVoltage ? "Voltage level" : "Current level"}
              value={level}
              onChange={setLevel}
              units={LEVEL_UNITS[source]}
            />
            <NumberField
              label="Compliance"
              value={compliance}
              onChange={setCompliance}
              units={LIMIT_UNITS[source]}
              hint={sourceIsVoltage ? "current limit" : "voltage limit"}
            />
          </div>

          <div className="toggle-row">
            <Toggle checked={autoRange} onChange={setAutoRange} label="Auto range" />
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
          <p className="hint-text">
            {wire === "4W"
              ? "Remote (Kelvin) sensing: the sense leads measure at the DUT, so lead resistance is cancelled (not available on the 3 A range)."
              : "Local sensing: voltage is measured at the force terminals, so lead resistance adds to the reading."}
          </p>
          {state.auto ? (
            <p className="hint-text">
              <em>auto</em>{" "}
              {state.auto.ohms != null
                ? `measured ${si(state.auto.ohms, "Ω", 4)} — `
                : "could not resolve a resistance — "}
              source {state.auto.source === "CURR" ? "current" : "voltage"}{" "}
              {si(state.auto.level, state.auto.source === "CURR" ? "A" : "V")}, limit{" "}
              {si(state.auto.compliance, state.auto.source === "CURR" ? "V" : "A")}
              {state.auto.note ? ` · ${state.auto.note}` : ""}
            </p>
          ) : null}

          <div className="output-block">
            <button
              type="button"
              className={`output-button${anyOutput ? " is-on" : ""}`}
              disabled={!connected}
              onClick={() => actions.setAllOutputs(!anyOutput)}
            >
              <span className="output-led" />
              {anyOutput ? "Output on" : "Output off"}
            </button>
            <p className="hint-text">
              {connected
                ? `Sourcing ${si(level, sourceUnit(source))} with a ${si(
                    compliance,
                    sourceIsVoltage ? "A" : "V",
                  )} limit`
                : "Connect an instrument to enable the output"}
            </p>
          </div>
        </Panel>

        <div className="readout-area">
          {devices.length === 0 ? (
            <div className="empty-state">
              <h3>No instrument connected</h3>
              <p>Point the sidebar at a B2901B on your LAN, or start the mock:</p>
              <code>python3 mock_b2901b.py --port 5025</code>
            </div>
          ) : (
            devices.map((letter) => {
              const device = state.devices[letter];
              const metrics = device.stats[quantity];
              return (
                <div
                  className="device-readouts"
                  key={letter}
                  style={{ "--dev": DEVICE_COLORS[letter] } as never}
                >
                  <div className="device-readouts-head">
                    <span className="device-letter">{letter}</span>
                    <span className="device-readouts-title">
                      {device.idn.split(",")[1] ?? "B2901B"} · {device.address}
                    </span>
                    <button
                      type="button"
                      className={`mini-switch${device.output ? " on" : ""}`}
                      onClick={() => actions.setOutput(letter, !device.output)}
                    >
                      OUT {device.output ? "ON" : "OFF"}
                    </button>
                  </div>
                  <div className="readout-grid">
                    <Readout label="Voltage" value={device.last?.volts} unit="V" accent="var(--readout-volt)" />
                    <Readout
                      label="Current"
                      value={device.last?.amps}
                      unit="A"
                      accent={DEVICE_COLORS[letter]}
                    />
                    <Readout label="R = V / I" value={device.last?.ohms} unit="Ω" accent="var(--readout-ohm)" />
                    <Readout label="Power" value={device.last?.watts} unit="W" accent="var(--readout-watt)" />
                  </div>
                  <StatRow
                    min={metrics.min}
                    max={metrics.max}
                    mean={metrics.mean}
                    std={metrics.std}
                    count={metrics.count}
                    unit={quantityUnit(quantity)}
                  />
                </div>
              );
            })
          )}
        </div>
      </div>

      <Panel
        title="Live measurement"
        subtitle={
          quantity === "ohms"
            ? "Resistance from every sample: R = V / I, read back from one acquisition"
            : "Every sample is appended to the session CSV"
        }
        className="plot-panel"
        actions={
          <div className="plot-controls">
            <Segmented
              value={quantity}
              onChange={setQuantity}
              options={[
                { value: "volts", label: "V" },
                { value: "amps", label: "I" },
                { value: "ohms", label: "R" },
                { value: "watts", label: "P" },
              ]}
            />
            <span className="divider" />
            <button
              type="button"
              className="btn ghost"
              disabled={!connected || busy === "measure"}
              onClick={() => actions.measureOnce()}
            >
              Measure once
            </button>
            <button
              type="button"
              className={`btn ${state.stream.running ? "danger" : "primary"}`}
              disabled={!connected}
              onClick={() =>
                state.stream.running ? actions.streamStop() : actions.streamStart(intervalMs)
              }
            >
              {state.stream.running ? "Stop" : "Run continuous"}
            </button>
            <div className="interval-field">
              <NumberField
                value={intervalMs}
                onChange={(value) => setIntervalMs(Math.max(0.1, value))}
                units={[
                  { label: "ms", scale: 1 },
                  { label: "s", scale: 1000 },
                ]}
                hint="below 20 ms the instrument's timer paces the samples"
              />
            </div>
            <button type="button" className="btn subtle" onClick={actions.clearBuffer}>
              Clear
            </button>
          </div>
        }
      >
        <Plot
          series={series}
          xLabel="Elapsed time (s)"
          yLabel={quantity === "ohms" ? "Resistance · R = V / I" : quantityLabel(quantity)}
          logY={logY}
          height={330}
          empty={
            connected
              ? quantity === "ohms"
                ? "press Run continuous to plot R = V / I"
                : "press Run continuous to start plotting"
              : "no instrument connected"
          }
          yFormat={(value) => axisTick(value, quantityUnit(quantity))}
        />
        {devices.map((letter) =>
          state.devices[letter].fault ? (
            <p className="warn-text" key={`fault-${letter}`}>
              {devices.length > 1 ? `${letter}: ` : ""}
              {state.devices[letter].fault}
            </p>
          ) : null,
        )}
        {quantity === "ohms" &&
        connected &&
        !devices.some((letter) => state.devices[letter].last?.ohms != null) ? (
          <p className="hint-text">
            R needs a live pair: turn the output on and source a level that puts real current
            through the DUT. With no excitation (or an open circuit) the quotient is noise, so it
            is shown as a dash instead of a number.
          </p>
        ) : null}
        <div className="strip-footer">
          <span>
            <em>interval</em> {fmtMs(state.stream.interval_ms)}
            {state.stream.achieved_ms
              ? ` · achieved ${fmtMs(state.stream.achieved_ms)}`
              : ""}
          </span>
          <span>
            <em>samples</em> {state.devices.A.stats.n + state.devices.B.stats.n}
          </span>
          <span>
            <em>buffered</em> {buffer.A.length + buffer.B.length}
          </span>
          <span>
            <em>pacing</em>{" "}
            {state.stream.mode === "timer"
              ? `timer burst${state.stream.aperture_ms ? ` · aperture ${fmtMs(state.stream.aperture_ms)}` : ""}`
              : "host"}
          </span>
          <span>
            <em>sync</em> {state.settings.sync_mode}
          </span>
        </div>
        {state.stream.running &&
        state.stream.achieved_ms &&
        state.stream.achieved_ms > state.stream.interval_ms * 1.5 ? (
          <p className="warn-text">
            The instrument is not keeping up: asked for {fmtMs(state.stream.interval_ms)}, measuring
            every {fmtMs(state.stream.achieved_ms)}. Shorten the aperture or lengthen the interval.
          </p>
        ) : null}
      </Panel>
    </div>
  );
}
