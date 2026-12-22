import { useEffect, useMemo, useRef, useState } from "react";
import AcFields from "./AcFields";
import FilterPanel, { filterLabel } from "./FilterPanel";
import NumberField from "./NumberField";
import Plot from "./Plot";
import Readout, { StatRow } from "./Readout";
import SavePlotButtons from "./SavePlotButtons";
import TargetSelect, { targetLabel } from "./TargetSelect";
import { Panel, Segmented, Toggle } from "./ui";
import { downloadCsv, timestampSlug } from "../lib/csv";
import { downloadPlotsPng } from "../lib/plotPng";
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
import { useStored } from "../lib/persist";
import type { AppApi } from "../hooks/useApp";
import type {
  AcSetting,
  DeviceLetter,
  Quantity,
  Reading,
  SourceFunc,
  WireMode,
} from "../lib/types";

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
  const [autoRange, setAutoRange, applyAutoRange] =
    useStored<boolean>("measure.auto_range", true);
  const [wire, setWire, applyWire] = useStored<WireMode>("measure.wire", "2W");
  const [intervalMs, setIntervalMs, applyInterval] =
    useStored<number>("measure.interval_ms", 100);
  // Live measurement defaults to resistance, derived from the same V/I pair
  // the instrument reports for each sample.
  const [quantity, setQuantity] = useStored<Quantity>("measure.quantity", "ohms");

  // Each card is sourced independently: A can hold 0.5 V while B forces 1 mA.
  const [sourceA, setSourceA] = useStored<SourceFunc>("measure.source.A", "VOLT");
  const [levelA, setLevelA] = useStored<number>("measure.level.A", 0.5);
  const [complianceA, setComplianceA] = useStored<number>("measure.compliance.A", 1e-3);
  const [sourceB, setSourceB] = useStored<SourceFunc>("measure.source.B", "VOLT");
  const [levelB, setLevelB] = useStored<number>("measure.level.B", 0.5);
  const [complianceB, setComplianceB] = useStored<number>("measure.compliance.B", 1e-3);

  // AC drive drafts, per card.  The toggle applies at once (it is a mode
  // switch); the amplitude and frequency ride along with the card's Apply, the
  // same way the level and compliance do.
  const [acDraft, setAcDraft] = useState<Record<DeviceLetter, AcSetting>>({
    A: { enabled: false, amplitude: 0, frequency: 1 },
    B: { enabled: false, amplitude: 0, frequency: 1 },
  });
  const acSignature = useRef<string | null>(null);
  useEffect(() => {
    const ac = state?.settings.ac;
    if (!ac) return;
    const signature = JSON.stringify(ac);
    if (signature === acSignature.current) return;
    acSignature.current = signature;
    // The bench is the source of truth for what the sine *is*: an amplitude is
    // only ever pushed by this panel's Apply, so adopting it cannot clobber a
    // number the operator is mid-way through typing for a different reason.
    setAcDraft({
      A: { ...ac.A },
      B: { ...ac.B },
    });
  }, [state?.settings.ac]);

  // The form mirrors each card's own programming. A first visit (or a fresh
  // auto-setup) adopts what the bench reports; after that the numbers typed
  // here win, so a state refresh cannot overwrite them mid-experiment.
  const applied = useRef<string | null>(null);
  useEffect(() => {
    if (!state) return;
    const signature = JSON.stringify([
      state.devices.A.source, state.devices.A.level, state.devices.A.compliance,
      state.devices.B.source, state.devices.B.level, state.devices.B.compliance,
      state.auto?.at ?? null,
    ]);
    if (signature === applied.current) return;
    const firstVisit = applied.current === null;
    applied.current = signature;
    const seed = (letter: "A" | "B") => {
      const dev = state.devices[letter];
      if (!dev.connected) return;
      const src = (dev.source ?? "VOLT") as SourceFunc;
      if (letter === "A") {
        setSourceA(src);
        setLevelA(dev.level ?? 0);
        setComplianceA(dev.compliance ?? 1e-3);
      } else {
        setSourceB(src);
        setLevelB(dev.level ?? 0);
        setComplianceB(dev.compliance ?? 1e-3);
      }
    };
    // The server is authoritative about what each card is programmed to do:
    // adopt it on load and whenever it changes (Apply, auto-setup, reconnect).
    // Typing here does not change it until Apply, so it cannot be clobbered
    // mid-edit.
    void firstVisit;
    seed("A");
    seed("B");
    applyAutoRange(state.settings.auto_range);
    applyWire(state.settings.wire);
    applyInterval(state.stream.interval_ms);
  }, [state?.devices.A.source, state?.devices.A.level, state?.devices.A.compliance,
      state?.devices.B.source, state?.devices.B.level, state?.devices.B.compliance,
      state?.auto?.at, state?.settings.auto_range, state?.settings.wire,
      state?.stream.interval_ms]);

  const devices = useMemo(
    () => (["A", "B"] as const).filter((letter) => state?.devices[letter].connected),
    [state?.devices.A.connected, state?.devices.B.connected],
  );

  // Cards this tab actually drives: connected *and* selected on the server.
  // Everything that energises or reads a unit -- Apply, Output, Measure once,
  // Run continuous -- goes through this list, so an unselected unit is neither
  // programmed nor measured.
  const selected = useMemo(
    () =>
      devices.filter((letter) =>
        (state?.settings.targets ?? []).includes(letter),
      ),
    [devices, state?.settings.targets],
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

  // Elapsed time is anchored at the oldest buffered sample, so the CSV rows
  // line up with the plotted x values.
  const startMs = useMemo(() => {
    let first = Infinity;
    for (const reading of [...buffer.A, ...buffer.B]) {
      const at = Date.parse(reading.time);
      if (Number.isFinite(at)) first = Math.min(first, at);
    }
    return Number.isFinite(first) ? first : null;
  }, [buffer]);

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
  const armed = selected.length > 0;
  // Cards a run has taken: the live view keeps going on the others, which is
  // how you watch one SMU while the other pulses.
  const liveBusy = state.stream.busy ?? [];
  const onlyBusy = selected.length > 0 && selected.every((l) => liveBusy.includes(l));
  const anyOutput = selected.some((letter) => state.devices[letter].output);

  const cardCfg: Record<DeviceLetter, { source: SourceFunc; level: number; compliance: number }> = {
    A: { source: sourceA, level: levelA, compliance: complianceA },
    B: { source: sourceB, level: levelB, compliance: complianceB },
  };
  const setCard = (
    letter: DeviceLetter,
    patch: Partial<{ source: SourceFunc; level: number; compliance: number }>,
  ) => {
    const next = { ...cardCfg[letter], ...patch };
    if (letter === "A") {
      setSourceA(next.source);
      setLevelA(next.level);
      setComplianceA(next.compliance);
    } else {
      setSourceB(next.source);
      setLevelB(next.level);
      setComplianceB(next.compliance);
    }
  };

  // "V"/"I" flips to a sensible starting pair for that function, but only when
  // the card is re-pointed: a value the operator typed is never overwritten.
  const flipCard = (letter: DeviceLetter) => {
    const current = cardCfg[letter];
    const next: SourceFunc = current.source === "VOLT" ? "CURR" : "VOLT";
    setCard(letter, {
      source: next,
      level: next === "VOLT" ? 0.5 : 1e-3,
      compliance: next === "VOLT" ? 1e-3 : 1,
    });
  };

  const apply = () =>
    Promise.all(
      selected.map((letter) =>
        actions.configure({
          device: letter,
          source: cardCfg[letter].source,
          level: cardCfg[letter].level,
          compliance: cardCfg[letter].compliance,
          auto_range: autoRange,
          wire,
          sync_mode: state.settings.sync_mode,
        }),
      ),
    ).then(() =>
      // the AC numbers ride along with Apply, the way level and compliance do
      Promise.all(
        selected
          .filter((letter) => acDraft[letter].enabled)
          .map((letter) =>
            actions.setAc({
              device: letter,
              amplitude: acDraft[letter].amplitude,
              frequency: acDraft[letter].frequency,
            }),
          ),
      ),
    );

  // The DC/AC switch is a mode, not a number: it applies immediately.  Turning
  // AC on with no amplitude yet seeds one from the programmed level, so the
  // switch does not silently do nothing.
  const toggleAc = (letter: DeviceLetter) => {
    const enabled = !acDraft[letter].enabled;
    let amplitude = acDraft[letter].amplitude;
    if (enabled && amplitude <= 0) {
      const cfg = cardCfg[letter];
      amplitude =
        Math.abs(cfg.level) * 0.1 ||
        (cfg.source === "VOLT" ? 0.1 : 1e-3);
    }
    setAcDraft((prev) => ({ ...prev, [letter]: { ...prev[letter], enabled, amplitude } }));
    void actions.setAc({ device: letter, enabled, amplitude });
  };

  const yLabel = quantity === "ohms" ? "Resistance · R = V / I" : quantityLabel(quantity);
  const yFormat = (value: number) => axisTick(value, quantityUnit(quantity));
  const plotted = series.some((line) => line.points.some((point) => Number.isFinite(point.y)));

  // Both cards belong to this one measure, so they leave together: one picture
  // with every trace, one table with a row per sample per card.
  const exportPng = () =>
    downloadPlotsPng(`live-${quantity}-${timestampSlug()}`, {
      title: "Live measurement",
      subtitle: `${yLabel} · ${devices.map((letter) => `device ${letter}`).join(" + ")}${
        state.stream.interval_ms ? ` · ${state.stream.interval_ms} ms interval` : ""
      }`,
      note: `${state.stream.running ? "streaming" : "stopped"} · ${buffer.A.length + buffer.B.length} buffered samples · keysight-connect`,
      plots: [
        {
          series,
          xLabel: "Elapsed time (s)",
          yLabel,
          logY,
          yFormat,
          empty: "no samples yet",
        },
      ],
    });

  const exportCsv = () => {
    // Same window as the plot (the newest 1500 samples per card), so the CSV
    // and the PNG describe the same stretch of the measurement.
    const rows: (string | number | null)[][] = [
      ["device", "timestamp", "elapsed_s", "volts", "amps", "ohms", "watts", "at_limit",
       "src_func", "v_set", "i_set"],
    ];
    devices.forEach((letter) => {
      buffer[letter]
        .slice(-1500)
        .forEach((reading) => {
          const at = Date.parse(reading.time);
          rows.push([
            letter,
            reading.time,
            startMs === null ? "" : Number(((at - startMs) / 1000).toFixed(6)),
            reading.volts,
            reading.amps,
            reading.ohms,
            reading.watts,
            reading.at_limit ?? "",
            reading.src_func ?? "",
            reading.v_set ?? "",
            reading.i_set ?? "",
          ]);
        });
    });
    downloadCsv(`live-${quantity}-${timestampSlug()}.csv`, rows);
  };

  return (
    <div className="tab-body measure-tab">
      <div className="measure-top">
        <Panel
          title="Source"
          subtitle={`Applies to ${targetLabel(state.settings.targets, devices)}`}
          className="source-card"
          actions={
            <div className="plot-controls">
              <button
                type="button"
                className="btn ghost"
                onClick={() => actions.autoSetup()}
                disabled={!armed || busy === "configure"}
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
          <TargetSelect app={app} />

          <div className="source-per-unit">
            {selected.length === 0 ? (
              <p className="hint-text">Switch on at least one SMU above to set it up.</p>
            ) : null}
            {selected.map((letter) => {
              const cfg = cardCfg[letter];
              const volts = cfg.source === "VOLT";
              return (
                <div className="source-unit" key={letter}>
                  <div className="source-unit-head">
                    <span className={`unit-tag dev-${letter.toLowerCase()}`}>{letter}</span>
                    <Segmented
                      value={cfg.source}
                      onChange={() => flipCard(letter)}
                      options={[
                        { value: "VOLT", label: "Source V" },
                        { value: "CURR", label: "Source I" },
                      ]}
                    />
                    <button
                      type="button"
                      className={`mini-switch${state.devices[letter].output ? " on" : ""}`}
                      onClick={() => actions.setOutput(letter, !state.devices[letter].output)}
                      title={`Switch ${letter}'s output`}
                    >
                      OUT {state.devices[letter].output ? "ON" : "OFF"}
                    </button>
                  </div>
                  <div className="source-fields">
                    <NumberField
                      label={
                        acDraft[letter].enabled
                          ? volts
                            ? "DC offset"
                            : "DC offset"
                          : volts
                            ? "Voltage level"
                            : "Current level"
                      }
                      value={cfg.level}
                      onChange={(value) => setCard(letter, { level: value })}
                      units={LEVEL_UNITS[cfg.source]}
                    />
                    <NumberField
                      label="Compliance"
                      value={cfg.compliance}
                      onChange={(value) => setCard(letter, { compliance: value })}
                      units={LIMIT_UNITS[cfg.source]}
                      hint={volts ? "current limit" : "voltage limit"}
                    />
                  </div>
                  <AcFields
                    value={acDraft[letter]}
                    onChange={(patch) => {
                      if (patch.enabled !== undefined) {
                        toggleAc(letter);
                        return;
                      }
                      setAcDraft((prev) => ({
                        ...prev,
                        [letter]: { ...prev[letter], ...patch },
                      }));
                    }}
                    units={LEVEL_UNITS[cfg.source]}
                    intervalMs={state.stream.interval_ms}
                  />
                </div>
              );
            })}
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
              disabled={!armed}
              onClick={() => actions.setAllOutputs(!anyOutput)}
            >
              <span className="output-led" />
              {anyOutput ? "Output on" : "Output off"}
            </button>
            <p className="hint-text">
              {!connected
                ? "Connect an instrument to enable the output"
                : !armed
                  ? "No unit selected — pick one above"
                  : selected
                      .map((letter) => {
                        const cfg = cardCfg[letter];
                        return `${letter}: ${si(cfg.level, sourceUnit(cfg.source))} / ${si(
                          cfg.compliance,
                          cfg.source === "VOLT" ? "A" : "V",
                        )}`;
                      })
                      .join(" · ")}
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
              // Which compliance the source is pinned on for the latest sample
              // (null when it is not limiting), so the panel can say so.
              const limitNow = device.last?.at_limit ?? null;
              // Apply programmes the card; the sample only becomes an answer
              // to it once a measurement lands (the backend takes one when the
              // output is on, so this is the output-off / busy case).
              const stale =
                !!device.programmed_at &&
                !!device.last &&
                Date.parse(device.last.time) < Date.parse(device.programmed_at);
              // A number on this card is only an answer to the setting beside
              // it when a sample landed after it was programmed.  Anything
              // older belongs to the previous setting: showing it (even dimmed)
              // is what made a freshly applied level look ignored, so the
              // readouts stand at a dash until the instrument answers.
              const answered = !!device.last && !stale;
              return (
                <div
                  className={`device-readouts${stale ? " is-stale" : ""}`}
                  key={letter}
                  style={{ "--dev": DEVICE_COLORS[letter] } as never}
                >
                  <div className="device-readouts-head">
                    <span className="device-letter">{letter}</span>
                    <span className="device-readouts-title">
                      {device.idn.split(",")[1] ?? "B2901B"} · {device.address}
                      {selected.includes(letter) ? "" : " · not selected"}
                      {liveBusy.includes(letter) ? " · busy with a run" : ""}
                    </span>
                    {stale ? (
                      <span
                        className="stale-tag"
                        title="The setting changed after the last sample. A fresh reading is taken as soon as the instrument answers (switch the output on, or press Measure once)."
                      >
                        waiting for a sample
                      </span>
                    ) : null}
                    <button
                      type="button"
                      className={`mini-switch${device.output ? " on" : ""}`}
                      onClick={() => actions.setOutput(letter, !device.output)}
                    >
                      OUT {device.output ? "ON" : "OFF"}
                    </button>
                  </div>
                  <div className="readout-grid">
                    <Readout label="Voltage" value={answered ? device.last?.volts : undefined} unit="V" accent="var(--readout-volt)" />
                    <Readout
                      label="Current"
                      value={answered ? device.last?.amps : undefined}
                      unit="A"
                      accent={DEVICE_COLORS[letter]}
                    />
                    <Readout label="R = V / I" value={answered ? device.last?.ohms : undefined} unit="Ω" accent="var(--readout-ohm)" />
                    <Readout label="Power" value={answered ? device.last?.watts : undefined} unit="W" accent="var(--readout-watt)" />
                  </div>
                  {/* What this card is programmed to do, next to what it
                      measures: the numbers from the Source card, so the effect
                      of an Apply is visible in one place. */}
                  <div className="programmed-line">
                    <span>
                      <em>programmed</em>{" "}
                      {si(device.level ?? 0, sourceUnit(device.source ?? "VOLT"))} · limit{" "}
                      {si(device.compliance ?? 0, (device.source ?? "VOLT") === "VOLT" ? "A" : "V")}
                      {device.output ? "" : " · output off"}
                    </span>
                    {limitNow ? (
                      <span
                        className="limit-tag"
                        title={
                          limitNow === "current"
                            ? "The source is holding its current compliance: the DUT wants more current than the limit allows, so the voltage sags to whatever the limit permits."
                            : "The source is holding its voltage compliance: the DUT needs more volts than the limit allows, so the current is whatever the DUT draws at that voltage."
                        }
                      >
                        on {si(device.compliance ?? 0, limitNow === "current" ? "A" : "V")} limit
                      </span>
                    ) : null}
                  </div>
                  {/* The fault used to live only under the plot, below the
                      fold: a card showing 2 V programmed next to -23 uV
                      measured needs the explanation right here. */}
                  {device.fault ? (
                    <p className="fault-line">{device.fault}</p>
                  ) : null}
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

      <FilterPanel app={app} />

      <Panel
        title="Live measurement"
        subtitle={
          (quantity === "ohms"
            ? "Resistance from every sample: R = V / I, read back from one acquisition"
            : "Every sample is appended to the session CSV") +
          (filterLabel(state.filters) ? ` · filtered (${filterLabel(state.filters)})` : "")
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
              disabled={!armed || onlyBusy || busy === "measure"}
              onClick={() => actions.measureOnce()}
            >
              Measure once
            </button>
            <button
              type="button"
              className={`btn ${state.stream.running ? "danger" : "primary"}`}
              disabled={!armed}
              onClick={() =>
                state.stream.running ? actions.streamStop() : actions.streamStart(intervalMs)
              }
            >
              {state.stream.running ? "Stop" : "Run continuous"}
            </button>
            <div className="interval-field">
              <NumberField
                label="Sample interval"
                value={intervalMs}
                onChange={(value) => setIntervalMs(Math.max(0.1, value))}
                units={[
                  { label: "ms", scale: 1 },
                  { label: "s", scale: 1000 },
                ]}
                hint="one sample per interval — and, on AC, one waveform step. Below 20 ms the instrument's timer paces the samples."
              />
            </div>
            <SavePlotButtons onPng={exportPng} onCsv={exportCsv} disabled={!plotted} />
            <button type="button" className="btn subtle" onClick={actions.clearBuffer}>
              Clear
            </button>
          </div>
        }
      >
        <Plot
          series={series}
          xLabel="Elapsed time (s)"
          yLabel={yLabel}
          logY={logY}
          height={330}
          empty={
            connected
              ? quantity === "ohms"
                ? "press Run continuous to plot R = V / I"
                : "press Run continuous to start plotting"
              : "no instrument connected"
          }
          yFormat={yFormat}
        />
        {state.stream.running && liveBusy.length ? (
          <p className="hint-text">
            Live view paused on {liveBusy.join(" + ")} while the{" "}
            {state.job.kind ?? "run"} runs — everything else keeps streaming.
          </p>
        ) : null}
        {state.stream.running && liveBusy.length && onlyBusy ? (
          <p className="warn-text">
            every selected unit is busy with that run; the plot keeps the last samples
            it collected
          </p>
        ) : null}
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
          {state.stream.missed ? (
            <span className="is-warn">
              <em>missed</em> {state.stream.missed}
            </span>
          ) : null}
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
