import { useEffect, useRef, useState } from "react";
import NumberField from "./NumberField";
import { Panel, Segmented, Toggle } from "./ui";
import type { AppApi } from "../hooks/useApp";
import type {
  FilterMode,
  FiltersState,
  HardwareFilters,
  SoftwareFilters,
} from "../lib/types";

const APERTURE_UNITS = [
  { label: "s", scale: 1 },
  { label: "ms", scale: 1e-3 },
  { label: "µs", scale: 1e-6 },
];

const MODES: { value: FilterMode; label: string }[] = [
  { value: "none", label: "Off" },
  { value: "moving", label: "Moving" },
  { value: "median", label: "Median" },
  { value: "ema", label: "EMA" },
];

/**
 * Two filters, deliberately separate.
 *
 * The instrument's own noise controls are the ones the B2900B actually has:
 * an integration time (aperture), an auto-zero correction and an analogue
 * low-pass on the output.  It has no measurement averaging -- its
 * :SENSe:AVERage commands are accepted and ignored -- so the digital filter is
 * the app's job, applied to every sample the backend publishes.  Both are in
 * force for every measurement: a run cannot opt out by forgetting them.
 */
export default function FilterPanel({ app }: { app: AppApi }) {
  const { state, actions, busy } = app;
  const server = state?.filters;
  const running = state?.job.state === "running";

  // Drafts, like the Source card: the numbers here are what you are about to
  // apply, not what the instruments are doing right now.
  const [hw, setHw] = useState<HardwareFilters>({
    aperture_s: 0,
    zero_cancel: false,
    output_filter: false,
    output_filter_hz: 1000,
    mains_hz: 50,
    mains_cycles: 0,
  });
  const [sw, setSw] = useState<SoftwareFilters>({ mode: "none", window: 5 });

  // Adopt what the server reports when it changes under us (first load, another
  // window, a run that reset the setting) -- but not while a draft is being
  // typed, which is why this compares signatures rather than objects.
  const applied = useRef<string | null>(null);
  useEffect(() => {
    if (!server) return;
    const signature = JSON.stringify([server.hardware, server.software]);
    if (signature === applied.current) return;
    applied.current = signature;
    setHw(server.hardware);
    setSw(server.software);
  }, [server]);

  if (!state || !server) return null;

  const cards = (["A", "B"] as const).filter((letter) => state.devices[letter].connected);
  const hwDirty =
    hw.aperture_s !== server.hardware.aperture_s ||
    hw.zero_cancel !== server.hardware.zero_cancel ||
    hw.output_filter !== server.hardware.output_filter ||
    hw.output_filter_hz !== server.hardware.output_filter_hz ||
    hw.mains_hz !== server.hardware.mains_hz ||
    hw.mains_cycles !== server.hardware.mains_cycles;
  const swDirty = sw.mode !== server.software.mode || sw.window !== server.software.window;
  const softwareActive = server.software.mode !== "none" && server.software.window > 1;

  const applyHardware = () => actions.setFilters({ hardware: hw });
  const applySoftware = () => actions.setFilters({ software: sw });

  return (
    <Panel
      title="Filtering"
      subtitle="Noise control on the instrument, and digital filtering in the app — both in force for every measurement"
      className="filter-panel"
      actions={
        <div className="filter-applied">
          {cards.length === 0 ? (
            <span className="badge">no instrument connected</span>
          ) : (
            cards.map((letter) => (
              <span className="badge" key={letter}>
                {letter}: {labelOf(server.applied[letter]?.mode ?? "none")}
                {server.applied[letter]?.active ? ` · ${server.applied[letter].window}` : ""}
              </span>
            ))
          )}
        </div>
      }
    >
      <div className="filter-grid">
        <section className="filter-block">
          <header>
            <h4>Instrument filter</h4>
            <span>Set on the SMU itself — every reading leaves the instrument already filtered</span>
          </header>

          <div className="wire-select">
            <span className="wire-select-label">Mains</span>
            <Segmented
              value={String(hw.mains_hz)}
              onChange={(next) => setHw({ ...hw, mains_hz: Number(next) })}
              options={[
                { value: "50", label: "50 Hz" },
                { value: "60", label: "60 Hz" },
              ]}
            />
            <Segmented
              value={String(hw.mains_cycles)}
              onChange={(next) => setHw({ ...hw, mains_cycles: Number(next) })}
              options={[
                { value: "0", label: "Off" },
                { value: "1", label: "1 cycle" },
                { value: "2", label: "2" },
                { value: "4", label: "4" },
              ]}
            />
            <span className="hint-text">
              {hw.mains_cycles > 0
                ? `${hw.mains_cycles} cycle${hw.mains_cycles > 1 ? "s" : ""} of ${hw.mains_hz} Hz = ${((hw.mains_cycles / hw.mains_hz) * 1e3).toFixed(3)} ms integration — nulls ${hw.mains_hz} Hz and its harmonics`
                : "Rejection by integration: a window of a whole mains cycle nulls the pickup. It sets the integration time, so it also caps the sample rate."}
            </span>
          </div>

          <div className="form-grid two">
            <NumberField
              label="Integration time"
              value={hw.aperture_s}
              onChange={(value) => setHw({ ...hw, aperture_s: Math.max(0, value) })}
              units={APERTURE_UNITS}
              hint={
                hw.mains_cycles > 0
                  ? `mains rejection is on: the window is ${((hw.mains_cycles / hw.mains_hz) * 1e3).toFixed(3)} ms (${hw.mains_cycles} × 1/${hw.mains_hz} Hz)`
                  : "0 = instrument picks (auto). Longer averages the ADC over more of the signal: less noise, slower samples."
              }
              disabled={hw.mains_cycles > 0}
            />
            <NumberField
              label="Output filter cutoff"
              value={hw.output_filter_hz}
              onChange={(value) => setHw({ ...hw, output_filter_hz: Math.max(1, value) })}
              units={[
                { label: "Hz", scale: 1 },
                { label: "kHz", scale: 1e3 },
              ]}
              hint="Low-pass on the source output (31.83 Hz – 31.83 kHz), so the DUT is driven with a quieter signal."
              disabled={!hw.output_filter}
            />
          </div>

          <div className="toggle-row">
            <Toggle
              checked={hw.zero_cancel}
              onChange={(value) => setHw({ ...hw, zero_cancel: value })}
              label="Zero cancel"
            />
            <button
              type="button"
              className="btn subtle"
              onClick={() => actions.captureZero()}
              disabled={running}
              title="With the DUT at zero (output off, or a 0 V / 0 A level), store the present reading as the offset"
            >
              Capture zero
            </button>
            <Toggle
              checked={hw.output_filter}
              onChange={(value) => setHw({ ...hw, output_filter: value })}
              label="Output low-pass"
            />
            <button
              type="button"
              className="btn primary"
              onClick={applyHardware}
              disabled={!hwDirty || running || busy === "configure"}
              title={
                running
                  ? "stop the run first: the aperture is part of its timing"
                  : !hwDirty
                    ? "nothing to apply yet — the draft matches what the instruments have"
                    : undefined
              }
            >
              Apply to instruments
            </button>
          </div>

          <p className="hint-text">
            Zero cancel is the B2900's null: <em>Capture zero</em> stores the present reading as
            the offset and the switch subtracts it from later readings — put the DUT at zero
            (output off, or a 0 V / 0 A level) before capturing, or you will subtract the device.
            This model has no continuous auto-zero and no measurement averaging of its own, which
            is why the digital filter below exists. These go out with every Apply, on connect and
            at the start of a run. A 3-gate run measures with the integration time above — unless
            its gate drive is a pulse train, whose window has to fit inside the pulse and so wins
            over this setting.
          </p>
        </section>

        <section className="filter-block">
          <header>
            <h4>Software filter</h4>
            <span>Applied by the app to every sample — before R and P are derived</span>
          </header>

          <div className="segmented-group">
            <span className="segmented-label">Filter</span>
            <Segmented
              value={sw.mode}
              onChange={(value) => setSw({ ...sw, mode: value })}
              options={MODES}
            />
          </div>

          <div className="form-grid two">
            <NumberField
              label="Window"
              value={sw.window}
              onChange={(value) => setSw({ ...sw, window: Math.round(value) })}
              units={[{ label: "samples", scale: 1 }]}
              hint="How many samples the filter keeps. Moving and median use the last N, EMA weights the newest by 2/(N+1)."
              disabled={sw.mode === "none"}
            />
            <div className="filter-actions">
              <button
                type="button"
                className="btn primary"
                onClick={applySoftware}
                disabled={!swDirty}
                title={!swDirty ? "nothing to apply yet — the draft matches what the server has" : undefined}
              >
                Apply
              </button>
              <button
                type="button"
                className="btn subtle"
                onClick={() => actions.resetFilterHistory()}
                disabled={!softwareActive}
                title="Forget the samples the filter is holding, without changing its setting"
              >
                Clear history
              </button>
            </div>
          </div>

          <p className="hint-text">
            {sw.mode === "none"
              ? "Off: every sample goes through untouched."
              : sw.mode === "median"
                ? `Median of the last ${sw.window}: a single spike is thrown away instead of being smeared over the whole window.`
                : sw.mode === "ema"
                  ? `Exponential: the newest sample gets weight 2/(${sw.window}+1), so the trace moves quickly but keeps a memory of earlier samples.`
                  : `Mean of the last ${sw.window} samples. R is the ratio of the filtered V and I, not a filtered ratio.`}{" "}
            It follows the measurement everywhere: the plot, the readouts, the stats, the run CSVs
            and the report.
          </p>
        </section>
      </div>
    </Panel>
  );
}

/** "moving 5" when a digital filter is on, "" when it is off -- for a panel
 *  subtitle, so a filtered plot says so instead of being taken for raw data. */
export function filterLabel(filters?: FiltersState): string {
  if (!filters) return "";
  const { mode, window } = filters.software;
  if (mode === "none" || window <= 1) return "";
  return `${labelOf(mode)} ${window}`;
}

function labelOf(mode: FilterMode): string {
  const found = MODES.find((m) => m.value === mode);
  return found ? found.label.toLowerCase() : mode;
}
