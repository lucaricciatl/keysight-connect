import { useEffect, useState } from "react";

export interface UnitOption {
  label: string;
  scale: number;
}

interface Props {
  label?: string;
  value: number;
  onChange: (value: number) => void;
  units?: UnitOption[];
  disabled?: boolean;
  hint?: string;
  width?: string;
}

function formatNumber(value: number): string {
  if (!Number.isFinite(value)) return "";
  const magnitude = Math.abs(value);
  if (magnitude !== 0 && (magnitude >= 1e9 || magnitude < 1e-6)) {
    return value.toExponential(4).replace(/\.?0+e/, "e");
  }
  return String(Number(value.toPrecision(7)));
}

/** Unit that renders |value| in the 1..1000 range, so a restored 1e-9 reads
 *  "1 nA" instead of "1e-9". Only values that would otherwise print in
 *  exponential form are re-scaled: 0.25 V must come back as "0.25", exactly as
 *  it was typed. Picked once per mount — switching units while the user types
 *  would move the digits under their cursor. */
function pickUnit(value: number, options: UnitOption[]): number {
  if (options.length <= 1) return 0;
  const magnitude = Math.abs(value);
  if (!Number.isFinite(magnitude) || magnitude === 0) return 0;
  if (magnitude >= 1e-6 && magnitude < 1e9) return 0;
  const index = options.findIndex((option) => {
    const scaled = magnitude / option.scale;
    return scaled >= 1 && scaled < 1000;
  });
  return index >= 0 ? index : 0;
}

export default function NumberField({
  label,
  value,
  onChange,
  units,
  disabled,
  hint,
  width,
}: Props) {
  const options = units && units.length ? units : [{ label: "", scale: 1 }];
  const [unitIndex, setUnitIndex] = useState(() => pickUnit(value, options));
  const unit = options[Math.min(unitIndex, options.length - 1)];
  const [text, setText] = useState(() => formatNumber(value / unit.scale));
  const [focused, setFocused] = useState(false);

  useEffect(() => {
    if (!focused) setText(formatNumber(value / unit.scale));
  }, [value, unit.scale, focused]);

  const commit = (raw: string) => {
    const parsed = Number.parseFloat(raw.replace(",", "."));
    if (!Number.isFinite(parsed)) return;
    onChange(parsed * unit.scale);
  };

  return (
    <div className="field" style={width ? { width } : undefined}>
      {label ? <label className="field-label">{label}</label> : null}
      <div className={`input-wrap${disabled ? " is-disabled" : ""}`}>
        <input
          inputMode="decimal"
          spellCheck={false}
          value={text}
          disabled={disabled}
          onChange={(event) => {
            setText(event.target.value);
            commit(event.target.value);
          }}
          onFocus={(event) => {
            setFocused(true);
            event.currentTarget.select();
          }}
          onBlur={() => {
            setFocused(false);
            setText(formatNumber(value / unit.scale));
          }}
        />
        {options.length > 1 ? (
          <select
            className="unit-select"
            value={unitIndex}
            disabled={disabled}
            onChange={(event) => {
              const next = Number(event.target.value);
              setUnitIndex(next);
              // Choosing a unit reinterprets the digits on screen: "10" with mA
              // picked means 10 mA.  Without this the displayed unit and the
              // programmed value drift apart, and a compliance typed as 10 and
              // then labelled mA is applied as 10 A -- a limit the DUT then
              // sits on (or never reaches) while the panel says otherwise.
              const picked = options[Math.min(next, options.length - 1)];
              const parsed = Number.parseFloat(text.replace(",", "."));
              if (Number.isFinite(parsed)) onChange(parsed * picked.scale);
            }}
          >
            {options.map((option, index) => (
              <option key={`${option.label}-${index}`} value={index}>
                {option.label}
              </option>
            ))}
          </select>
        ) : (
          <span className="unit">{unit.label}</span>
        )}
      </div>
      {hint ? <span className="field-hint">{hint}</span> : null}
    </div>
  );
}
