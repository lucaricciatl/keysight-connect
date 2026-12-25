import NumberField from "./NumberField";
import { Segmented } from "./ui";
import type { UnitOption } from "../lib/format";
import type { AcSetting } from "../lib/types";

interface Props {
  value: AcSetting;
  onChange: (patch: Partial<AcSetting>) => void;
  /** Units of the amplitude: the same V / A options the level field offers. */
  units: UnitOption[];
  /**
   * Sample interval the panel is running at, in ms.  The sine is stepped once
   * per sample, so this decides how many points per cycle a frequency gets --
   * shown, because it is the real limit on the frequency.
   */
  intervalMs?: number;
  /** What the DC level means while AC is on ("offset"). */
  showToggle?: boolean;
  /**
   * The selector's label.  The 3-gate tab shows two of these blocks at once --
   * one per card -- so the default "Drive" leaves them indistinguishable.
   */
  label?: string;
  disabled?: boolean;
  /**
   * Show amplitude and frequency even while AC is off.  A panel whose AC toggle
   * is disabled *by* the current frequency (a square wave too slow for the gate
   * phase) would otherwise hide the one field that unlocks it.
   */
  showFields?: boolean;
}

/**
 * DC / AC selector for a card's source.
 *
 * The B2900B has no AC source: this is the app stepping the level along a sine,
 * one step per sample (the same thing the datasheet calls "DC to low-frequency
 * AC" via its list/AWG capability).  The sample clock is the waveform clock,
 * which is why the points per cycle matter and are shown next to the fields.
 */
export default function AcFields({
  value,
  onChange,
  units,
  intervalMs,
  showToggle = true,
  label = "Drive",
  disabled,
  showFields = false,
}: Props) {
  const points =
    intervalMs && value.frequency > 0
      ? 1000 / (value.frequency * intervalMs)
      : null;
  const thin = points !== null && points < 4;

  return (
    <div className="ac-block">
      {showToggle ? (
        <div className="segmented-group">
          <span className="segmented-label">{label}</span>
          {/* Only AC can be unavailable -- DC is always a level the source can
              hold -- so the AC option is the one that greys out, and DC stays
              clickable: a sine left on from another tab can always be cleared
              here instead of forcing a mode change first. */}
          <Segmented
            value={value.enabled ? "AC" : "DC"}
            onChange={(next) => onChange({ enabled: next === "AC" })}
            options={[
              { value: "DC", label: "DC" },
              { value: "AC", label: "AC", disabled },
            ]}
          />
        </div>
      ) : null}

      {value.enabled || showFields ? (
        <>
          <div className="form-grid two">
            <NumberField
              label="Amplitude (peak)"
              value={value.amplitude}
              onChange={(next) => onChange({ amplitude: Math.max(0, next) })}
              units={units}
              disabled={disabled}
              hint="added to the DC level: the source swings ± this"
            />
            <NumberField
              label="Frequency"
              value={value.frequency}
              onChange={(next) => onChange({ frequency: Math.max(0.001, next) })}
              units={[
                { label: "Hz", scale: 1 },
                { label: "mHz", scale: 1e-3 },
              ]}
              disabled={disabled}
              hint={
                points === null
                  ? undefined
                  : `${points.toFixed(points < 10 ? 1 : 0)} points per cycle at this interval`
              }
            />
          </div>
          {thin ? (
            <p className="warn-text">
              {points?.toFixed(1)} points per cycle — too few to see the waveform. At{" "}
              {value.frequency} Hz the sample interval has to be at most{" "}
              {fmtInterval(1000 / (value.frequency * 4))} for four points per cycle (the source
              is stepped once per sample, so the interval is the waveform clock). Above a
              couple of hertz, drive the DUT from the Pulses tab instead: Read
              “Both phases (AC)” is a square wave at the same frequency, clocked by
              the instrument rather than by the app.
            </p>
          ) : null}
        </>
      ) : null}
    </div>
  );
}

/** "250 ms" / "1.2 s" -- the interval a frequency needs, in the unit that reads best. */
function fmtInterval(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "—";
  if (ms >= 1000) return `${(ms / 1000).toFixed(ms >= 10_000 ? 0 : 1)} s`;
  if (ms >= 10) return `${Math.round(ms)} ms`;
  return `${ms.toFixed(1)} ms`;
}
